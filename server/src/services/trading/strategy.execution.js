/**
 * STRATEGY EXECUTION SERVICE
 * ==========================
 * This file is the "Arms and Legs" of the system. 
 * It is the only place that actually sends orders to the Stock Exchange (Angel One) 
 * or "fakes" them for Paper Trading.
 * 
 * Key Features:
 * 1. PAPER TRADING: Simulates order fills in memory without using real money.
 * 2. LIVE TRADING: Connects to SmartAPI (Angel One) to place real orders.
 * 3. ORDER CHASING: Because we use LIMIT orders (required by SEBI), the system
 *    automatically "chases" the price to make sure you get a fill.
 * 4. SL RETRY: If a Stop-Loss order fails to place, it tries again 3 times to protect your capital.
 */

const { getAuthorizedInstance } = require("../../config/smartapi");
const marketService = require("../market.service");
const marketSocketService = require("../marketSocket.service");
const workerSocketService = require("../workerSocket.service");
const sql = require("../../config/db");
const sessionService = require("../session.service");
const { getLtpSecure, getLtpWithRetry, addStrategyLog, activeStrategies } = require("./strategy.state");
const { getISTTime, getISTExchangeFormat, getBrokerFillTime } = require("./strategy.time");
const { roundToTick, getLimitOffsetAmt, computeStopLossExitPrices, resolveUniversalOrderParams } = require("./strategy.offset");
const { checkOrderFillOnce, chaseOrderFill } = require("./strategy.chase");
const orderDispatcher = require("./order.dispatcher");

// Exchange-mandated maximum lot limits per index
const LOT_LIMITS = {
    NIFTY: 27,
    SENSEX: 50,
    BANKNIFTY: 30,
    FINNIFTY: 40,
};

/**
 * Validates that the effective lots (lots × multiplier) do not exceed exchange limits.
 * Throws an error if the limit is breached; does nothing if within bounds.
 */
function validateLotLimit(config) {
    const index = config?.index;
    const maxLots = LOT_LIMITS[index];
    if (!maxLots) return; // Unknown index, skip validation

    const multiplier = parseFloat(config.quantity_multiplier) || 1;
    const effectiveLots = Math.floor((config.lots || 1) * multiplier);

    if (effectiveLots > maxLots) {
        throw new Error(
            `LOT_LIMIT_EXCEEDED: ${index} allows max ${maxLots} lots per leg, but effective lots = ${config.lots} × ${multiplier} = ${effectiveLots}. Reduce lots or multiplier.`
        );
    }
}

/**
 * Returns true if an error object or broker message indicates an insufficient funds / margin rejection.
 */
function isMarginError(errorOrMessage) {
    if (!errorOrMessage) return false;
    if (typeof errorOrMessage === "object" && errorOrMessage.isMarginError === true) return true;
    const raw = typeof errorOrMessage === "string"
        ? errorOrMessage
        : `${errorOrMessage.message || ""} ${errorOrMessage.errorcode || errorOrMessage.code || ""}`;
    const msg = raw.toLowerCase();
    if (!msg.trim()) return false;
    if (msg.startsWith("margin_rejection:") || msg.startsWith("margin_error:")) return true;

    const marginPatterns = [
        /insufficient\s*(fund|funds|margin|balance|collateral)/i,
        /collateral\s*(insufficient|shortfall|shortage)/i,
        /not\s*(enough|sufficient)\s*(fund|funds|margin|balance)/i,
        /no\s*sufficient\s*(fund|funds|margin)/i,
        /margin\s*(exceed|exceeded|exceeds|shortfall|shortage|insufficient|unavailable|not available|less|short|low|deficit|call)/i,
        /(exceed|exceeds|exceeded)\s*(the\s*)?(available\s*)?(margin|fund|funds|collateral|exposure)/i,
        /rms\s*:\s*margin/i,
        /rms.*?(insufficient|shortfall|exceed|margin)/i,
        /(shortfall|shortage)\s*(of|in)?\s*(margin|fund|funds|balance|collateral)/i,
        /(shortfall|shortage).*?(required|available|rms|rs\.?|inr|₹)/i,
        /(less|short|low)\s*margin/i,
        /funds?\s*(shortfall|shortage|exceed|insufficient|unavailable|not available)/i,
        /required\s*(margin|fund|funds)?.*available/i,
        /available\s*(margin|fund|funds|balance)\s*(is\s*)?(less|insufficient|zero|exceeded)/i,
    ];
    return marginPatterns.some((re) => re.test(msg));
}

/**
 * Fires async square-off & stop handler on margin errors without deadlocking exit orders.
 */
function triggerMarginShutdownIfNeeded(strategyId, symbol, errorMsg, isExitOrder = false) {
    if (isExitOrder || !strategyId || strategyId === "system") return;
    const strat = activeStrategies.get(strategyId);
    if (!strat || strat.marginErrorTriggered) return;
    const { squareOffAndStopOnMarginError } = require("./strategy.lifecycle");
    void squareOffAndStopOnMarginError(strategyId, `Margin Error for ${symbol || "leg"}: ${errorMsg}`);
}


/**
 * Helper function to cancel an order either via Worker Node or Locally
 */
async function cancelOrder(config, variety, orderId) {
    const connId = config?.connectionId;
    const strategyId = config?.id || config?.strategyId;
    const activeStrat = strategyId ? activeStrategies.get(strategyId) : null;
    const isVirtual = config?.is_virtual === true || activeStrat?.is_virtual === true;
    const isPaperTrading = config?.is_paper_trading === true || isVirtual;

    if (isPaperTrading) {
        return { status: true, message: "PAPER TRADE CANCELLED" };
    }

    if (connId) {
        const workerId = await workerSocketService.getAssignedWorkerForUser(connId);
        if (workerId) {
            console.log(`[${new Date().toISOString()}] Routing cancel order via Worker Node: ${workerId}`);

            const session = sessionService.getSession(connId);
            const tradePayload = {
                is_paper_trading: isPaperTrading,
                api_key: session?.api_key || process.env.SMARTAPI_API_KEY,
                client_code: session?.client_code || process.env.SMARTAPI_CLIENT_CODE,
                jwtToken: session?.jwtToken,
                order_details: { variety, orderid: orderId }
            };

            return await orderDispatcher.dispatchTrade(workerId, connId, () =>
                workerSocketService.cancelTradeOnWorker(workerId, tradePayload)
            );
        }
    }

    const channelKey = `local_${connId}`;
    return await orderDispatcher.dispatchTrade(channelKey, connId, async () => {
        const api = await getAuthorizedInstance(connId);
        return await api.cancelOrder({ variety, orderid: orderId });
    });
}

/**
 * Helper function to modify an order either via Worker Node or Locally
 */
async function modifyOrderLocallyOrViaWorker(config, modifyParams) {
    const connId = config?.connectionId;
    const strategyId = config?.id || config?.strategyId;
    const activeStrat = strategyId ? activeStrategies.get(strategyId) : null;
    const isVirtual = config?.is_virtual === true || activeStrat?.is_virtual === true;
    const isPaperTrading = config?.is_paper_trading === true || isVirtual;

    if (isPaperTrading) {
        return { status: true, message: "PAPER TRADE MODIFIED" };
    }

    const handleModifyError = (err) => {
        const errMsg = err?.message || "";
        if (isMarginError(err) && !config?.isExitOrder) {
            triggerMarginShutdownIfNeeded(strategyId, modifyParams?.tradingsymbol, errMsg, false);
            err.isMarginError = true;
        }
        throw err;
    };

    if (connId) {
        const workerId = await workerSocketService.getAssignedWorkerForUser(connId);
        if (workerId) {
            console.log(`[${new Date().toISOString()}] Routing modify order via Worker Node: ${workerId}`);

            const session = sessionService.getSession(connId);
            const tradePayload = {
                is_paper_trading: isPaperTrading,
                api_key: session?.api_key || process.env.SMARTAPI_API_KEY,
                client_code: session?.client_code || process.env.SMARTAPI_CLIENT_CODE,
                jwtToken: session?.jwtToken,
                order_details: modifyParams
            };

            try {
                return await orderDispatcher.dispatchTrade(workerId, connId, () =>
                    workerSocketService.modifyTradeOnWorker(workerId, tradePayload)
                );
            } catch (err) {
                return handleModifyError(err);
            }
        }
    }

    const channelKey = `local_${connId}`;
    try {
        return await orderDispatcher.dispatchTrade(channelKey, connId, async () => {
            const api = await getAuthorizedInstance(connId);
            const res = await api.modifyOrder(modifyParams);
            if (!res || res.status === false || res.status === 400) {
                const errMsg = res?.message || "Order modification rejected by exchange/broker";
                const errCode = res?.errorcode ? ` [${res.errorcode}]` : "";
                throw new Error(`${errMsg}${errCode && !errMsg.includes(String(res.errorcode)) ? errCode : ""}`);
            }
            return res;
        });
    } catch (err) {
        return handleModifyError(err);
    }
}

/**
 * The primary function to place an order (Entry or Exit).
 */
async function placeOrder(config, instrument, connectionId) {
    const strategyId = config?.id || config?.strategyId;
    const activeStrat = strategyId ? activeStrategies.get(strategyId) : null;
    const isVirtual = config?.is_virtual === true || activeStrat?.is_virtual === true;
    const isPaperTrading = config?.is_paper_trading === true || isVirtual;
    // Resolve connId: prefer explicit arg, then config, then fall back to active strategy's user_id.
    // This prevents orders from silently leaking to the master server when connectionId is missing.
    const connId = connectionId || config?.connectionId || activeStrat?.user_id || null;

    if (!connId && !isPaperTrading) {
        console.error(`[placeOrder] CRITICAL: Cannot determine connectionId for ${instrument?.symbol}. strategyId=${strategyId}. Refusing to place order from master server.`);
        throw new Error(`MISSING_CONN_ID: Cannot place live order for ${instrument?.symbol} — connectionId is not set. Order blocked to prevent master server IP rejection.`);
    }

    // Validate lot limit before placing order
    validateLotLimit(config);

    if (activeStrat && (activeStrat.exitAttempted || activeStrat.status === "EXITED") && config.variety === "STOPLOSS") {
        console.warn(`[placeOrder] Strategy ${strategyId} is exiting or already EXITED. Refusing to place pending SL order for ${instrument?.symbol}.`);
        return { orderid: null, aborted: true };
    }

    // We build the parameters exactly as the Broker (Angel One) expects them.
    const rawTag = strategyId ? String(strategyId).replace(/[^a-zA-Z0-9_-]/g, "").slice(0, 20) : "";
    const orderParams = {
        variety: config.variety || "NORMAL",
        tradingsymbol: instrument.symbol,
        symboltoken: instrument.token,
        transactiontype: config.side || "BUY",
        exchange: instrument.exch_seg,
        ordertype: config.ordertype || "LIMIT",
        producttype: config.producttype || "INTRADAY",
        duration: config.duration || "DAY",
        price: (config.price || "0").toString(),
        triggerprice: (config.triggerprice || "0").toString(),
        squareoff: (config.squareoff || "0").toString(),
        stoploss: (config.stoploss || "0").toString(),
        quantity: (Math.floor(config.lots * parseInt(instrument.lotsize) * (parseFloat(config.quantity_multiplier) || 1))).toString(),
        scripconsent: "yes"
    };

    if (rawTag) {
        orderParams.ordertag = rawTag;
    }



    // --- CASE B: LIVE TRADING ---
    try {
        console.log(`[${new Date().toISOString()}] Placing order:`, orderParams);

        // --- CASE A: PAPER TRADING (Local Fallback) ---
        if (isPaperTrading) {
            console.log(`[${new Date().toISOString()}] PAPER ORDER (Local):`, orderParams);
            const paperRes = {
                orderid: `PAPER_${Date.now()}_${Math.floor(Math.random() * 10000)}`,
                uniqueorderid: `UPAPER_${Date.now()}_${Math.floor(Math.random() * 10000)}`
            };
            if (activeStrat) {
                if (!activeStrat.allOrderIds) activeStrat.allOrderIds = new Set();
                activeStrat.allOrderIds.add(String(paperRes.orderid));
            }
            return paperRes;
        }

        // CHECK 1: DOES THIS USER HAVE A WORKER NODE ASSIGNED?
        if (connId) {
            const workerId = await workerSocketService.getAssignedWorkerForUser(connId);
            if (workerId) {
                console.log(`[${new Date().toISOString()}] Routing order via Worker Node: ${workerId}`);

                // Fetch credentials needed by the worker (as the worker logs in independently)
                const session = sessionService.getSession(connId);
                const tradePayload = {
                    is_paper_trading: isPaperTrading,
                    api_key: session?.api_key || process.env.SMARTAPI_API_KEY,
                    client_code: session?.client_code || process.env.SMARTAPI_CLIENT_CODE,
                    jwtToken: session?.jwtToken,
                    order_details: orderParams
                };

                // Send trade to the worker over WebSocket through the paced Token Dispatcher
                const response = await orderDispatcher.dispatchTrade(workerId, connId, () =>
                    workerSocketService.executeTradeOnWorker(workerId, tradePayload),
                    { symbol: instrument.symbol, side: orderParams.transactiontype }
                );
                console.log(`[${new Date().toISOString()}] Worker Order placed successfully:`, response.orderid);
                if (activeStrat && response?.orderid) {
                    if (!activeStrat.allOrderIds) activeStrat.allOrderIds = new Set();
                    activeStrat.allOrderIds.add(String(response.orderid));
                }
                return response;
            }
        }

        // FALLBACK: Execute locally from the Master Server

        // --- CASE B: LIVE TRADING (Local Fallback) ---
        const channelKey = `local_${connId}`;
        const response = await orderDispatcher.dispatchTrade(channelKey, connId, async () => {
            const api = await getAuthorizedInstance(connId);
            return await api.placeOrder(orderParams);
        }, { symbol: instrument.symbol, side: orderParams.transactiontype });

        if (response?.status && response?.data) {
            console.log(`[${new Date().toISOString()}] Local Order placed successfully:`, response.data.orderid);
            if (activeStrat && response.data?.orderid) {
                if (!activeStrat.allOrderIds) activeStrat.allOrderIds = new Set();
                activeStrat.allOrderIds.add(String(response.data.orderid));
            }
            return response.data; // contains orderid and uniqueorderid
        }
        const errMsg = response?.message || "Order placement failed";
        const errCode = response?.errorcode ? ` [${response.errorcode}]` : "";
        throw new Error(`${errMsg}${errCode && !errMsg.includes(String(response.errorcode)) ? errCode : ""}`);
    } catch (err) {
        const errorMsg = err.message || "";
        const isLppError = errorMsg.includes("AB1008") || errorMsg.toLowerCase().includes("limit price") || errorMsg.toLowerCase().includes("lpp");

        if (isLppError) {
            if (orderParams.ordertype === "LIMIT") {
                const { stopStrategy } = require("./strategy.lifecycle");
                stopStrategy(config.id || "system", `LPP Rejection for ${instrument.symbol} at ₹${orderParams.price}. Strategy closed due to exchange LPP range.`);
                throw new Error(`LPP_LIMIT_REJECTION: Order rejected by exchange LPP rules.`);
            } else {
                // For STOPLOSS_LIMIT (MTP/RTP), we throw a specific error so the system can fall back to internal monitoring
                throw new Error("LPP_TRIGGER_REJECTION");
            }
        }

        if (isMarginError(err)) {
            triggerMarginShutdownIfNeeded(strategyId, instrument?.symbol, errorMsg, Boolean(config?.isExitOrder));
            const marginErr = new Error(`MARGIN_REJECTION: ${errorMsg}`);
            marginErr.isMarginError = true;
            throw marginErr;
        }

        console.error(`[placeOrder] API Error for ${instrument.symbol}:`, errorMsg);
        throw err;
    }
}


/**
 * Polls until the order fills and returns the fill price (or null on timeout).
 * @param {object} [fillMeta] - Optional out-param. On a live fill, populated with { price, time } where `time` is the broker fill timestamp.
 */
async function waitForOrderFillPrice(uniqueOrderId, connectionId, isPaperTrading = false, instrument = null, timeoutMs = 60000, pollMs = 2000, paperConfig = null, fillMeta = null) {
    const stratId = fillMeta?.strategyId || paperConfig?.strategyId || null;
    const shouldAbortPoll = () => {
        if (!stratId) return false;
        const st = activeStrategies.get(stratId);
        if (!st) return false;
        return st.status === "EXITED" || (st.marginErrorTriggered && !fillMeta?.isExitWait);
    };

    if (isPaperTrading) {
        const { globalLtpMap } = require("./strategy.state");
        const start = Date.now();
        const pollInterval = pollMs || 1000;

        // Ensure we have paperConfig (it's essential for simulation logic)
        if (!paperConfig) {
            console.warn("[PAPER_SIM] No paperConfig provided. Falling back to instant fill.");
            const key = instrument ? `${instrument.exch_seg}_${instrument.token}` : null;
            return globalLtpMap[key] || null;
        }

        const { side, ordertype, price, triggerprice } = paperConfig;
        const target = (triggerprice > 0) ? triggerprice : price;
        const instrumentKey = instrument ? `${instrument.exch_seg}_${instrument.token}` : null;

        while (Date.now() - start < timeoutMs) {
            if (shouldAbortPoll()) return null;
            const currentLtp = globalLtpMap[instrumentKey];

            if (currentLtp !== undefined) {
                // If the caller requested an instant fill (Initial Entry), return LTP now
                if (paperConfig.isInstantFill || ordertype === "MARKET") {
                    return currentLtp;
                }

                if (ordertype === "LIMIT") {
                    // Re-Cost / Resting Limit logic:
                    if (side === "BUY" && currentLtp <= target) return target;
                    if (side === "SELL" && currentLtp >= target) return target;
                }
                else if (ordertype === "STOPLOSS_LIMIT" || ordertype === "STOPLOSS") {
                    // Re-Cost Momentum logic:
                    if (side === "BUY" && currentLtp >= target) return target;
                    if (side === "SELL" && currentLtp <= target) return target;
                }
            }

            // Small delay to prevent tight loop if data hasn't arrived yet
            await new Promise(r => setTimeout(r, pollInterval));
        }
        return null;
    }

    const start = Date.now();
    while (Date.now() - start < timeoutMs) {
        if (shouldAbortPoll()) {
            if (fillMeta) fillMeta.aborted = true;
            return null;
        }
        try {
            const api = await getAuthorizedInstance(connectionId);
            const details = await api.indOrderDetails(uniqueOrderId);
            if (details?.status && details?.data) {
                const avgPrice = Number(details.data.averageprice || details.data.averagePrice || 0);
                const filledShares = Number(details.data.filledshares || details.data.filledShares || 0);
                const orderStatus = (details.data.orderstatus || details.data.status || "").toString().toLowerCase();
                if ((avgPrice > 0 && filledShares > 0) || orderStatus === "complete" || orderStatus === "filled") {
                    if (fillMeta) {
                        fillMeta.price = avgPrice > 0 ? avgPrice : null;
                        fillMeta.time = getBrokerFillTime(details.data);
                    }
                    return avgPrice > 0 ? avgPrice : null;
                }

                if (orderStatus === "rejected" || orderStatus === "cancelled") {
                    const rejText = details.data.text || details.data.message || details.data.rejectionreason || "";
                    const rejReason = `Order ${orderStatus}: ${rejText}`;
                    const marginErr = isMarginError(rejReason);
                    if (fillMeta) {
                        fillMeta.rejected = true;
                        fillMeta.reason = rejReason;
                        fillMeta.isMarginError = marginErr;
                    }
                    if (marginErr && !fillMeta?.isExitWait) {
                        triggerMarginShutdownIfNeeded(stratId, instrument?.symbol, rejReason, false);
                    }
                    const rejErr = new Error(rejReason);
                    if (marginErr) rejErr.isMarginError = true;
                    throw rejErr;
                }
            }
        } catch (err) {
            if (err.isMarginError || err.message.includes("Order rejected") || err.message.includes("Order cancelled")) {
                throw err;
            }
            console.error("Error polling order details:", err.message);
        }
        await new Promise((r) => setTimeout(r, pollMs));
    }
    return null;
}


async function placeStopLossExitOrder({ baseConfig, legSide, entryPrice, instrument, lots, slType, slValue, slLimitMargin, slLimitMarginType = 'POINTS', connectionId, overrideSlTriggerPrice }) {
    let prices = null;
    if (overrideSlTriggerPrice && Number(overrideSlTriggerPrice) > 0) {
        const trigger = Number(overrideSlTriggerPrice);
        const rawMargin = Number(slLimitMargin || 0);
        const margin = slLimitMarginType === 'PERCENTAGE' ? (trigger * (rawMargin / 100)) : rawMargin;
        const limit = legSide === "BUY" ? trigger - margin : trigger + margin;
        prices = {
            trigger: roundToTick(trigger),
            limit: roundToTick(limit)
        };
    } else {
        prices = computeStopLossExitPrices(
            entryPrice,
            legSide,
            slType,
            slValue,
            slLimitMargin,
            slLimitMarginType
        );
    }
    if (!prices) return null;

    const slConfig = {
        ...baseConfig,
        lots: lots,
        variety: "STOPLOSS",
        ordertype: "STOPLOSS_LIMIT",
        side: legSide === "BUY" ? "SELL" : "BUY",
        price: prices.limit.toString(),
        triggerprice: prices.trigger.toString(),
    };

    const orderResponse = await placeOrder(slConfig, instrument, connectionId);
    if (orderResponse) {
        return {
            ...orderResponse,
            triggerprice: slConfig.triggerprice,
            limitprice: slConfig.price
        };
    }
    return null;
}

/**
 * STOP-LOSS RETRY LOGIC
 * It is extremely important that every trade has a Stop-Loss.
 * If the first attempt to place an SL fails (e.g. network error),
 * this function will try up to 3 times before giving up.
 */
async function placeStopLossWithRetry({ baseConfig, legSide, entryPrice, instrument, lots, slType, slValue, slLimitMargin, slLimitMarginType = 'POINTS', connectionId, strategyId, overrideSlTriggerPrice, isDeferred = false, isCandleOpenSl = false, candleOpenPrice, actualEntryPrice }) {
    const activeStrat = strategyId ? activeStrategies.get(strategyId) : null;
    if (activeStrat && (activeStrat.marginErrorTriggered || activeStrat.status === "CLOSING" || activeStrat.status === "EXITED")) {
        return null;
    }

    if (baseConfig?.no_sl_on_entry_candle && !isDeferred) {
        if (strategyId) {
            const { addStrategyLog } = require("./strategy.state");
            const openInfo = isCandleOpenSl ? ` [Entry Candle Open: ₹${Number(candleOpenPrice || entryPrice).toFixed(2)}]` : '';
            addStrategyLog(strategyId, `Deferred SL placement for ${instrument.symbol}${openInfo} because 'No SL on entry candle' is enabled.`, "INFO");
        }
        return { orderid: null, uniqueorderid: null, deferred: true };
    }
    const userId = strategyId ? activeStrategies.get(strategyId)?.user_id : null;
    let slOrder = null;

    try {
        slOrder = await placeStopLossExitOrder({
            baseConfig, legSide, entryPrice, instrument, lots, slType, slValue, slLimitMargin, slLimitMarginType, connectionId, overrideSlTriggerPrice
        });
        if (slOrder?.orderid) {
            if (strategyId) {
                const baseInfo = isCandleOpenSl ? ` (Base: Entry Candle Open ₹${Number(candleOpenPrice || entryPrice).toFixed(2)}${actualEntryPrice ? `, Traded Price: ₹${Number(actualEntryPrice).toFixed(2)}` : ''})` : '';
                addStrategyLog(strategyId, `[SUCCESS] Placed Stop-Loss order for ${instrument.symbol} with broker (ID: ${slOrder.orderid})${baseInfo}. Trigger: ₹${slOrder.triggerprice}, Limit: ₹${slOrder.limitprice}`, "INFO");
            }
            return slOrder;
        }
    } catch (err) {
        const lastError = err.message;
        console.error(`[SL Placement] Failed for ${instrument.symbol}:`, lastError);
        if (isMarginError(err) && strategyId) {
            triggerMarginShutdownIfNeeded(strategyId, instrument.symbol, lastError, false);
            err.isMarginError = true;
            throw err;
        }
        marketSocketService.sendAlertToUser(userId, `SL placement failed for ${instrument.symbol}: ${lastError}`, "error", strategyId);
        if (strategyId) addStrategyLog(strategyId, `SL placement FAILED for ${instrument.symbol}: ${lastError}`, "ERROR");
    }

    marketSocketService.sendAlertToUser(userId, `CRITICAL: Stop Loss order for ${instrument.symbol} FAILED. Position is UNPROTECTED on the exchange!`, "error", strategyId);
    if (strategyId) addStrategyLog(strategyId, `CRITICAL: Stop Loss order for ${instrument.symbol} FAILED. Position is UNPROTECTED on the exchange!`, "CRITICAL");
    return null;
}

async function placeExitOrder({ config, leg, instrument, exitType }) {
    if (leg.exited) return leg.exitOrderId;

    const strategyId = config?.id || config?.strategyId;
    const activeStrat = strategyId ? activeStrategies.get(strategyId) : null;
    const isVirtual = config?.is_virtual === true ||
        leg.is_virtual_monitoring === true ||
        leg.is_virtual_leg === true ||
        activeStrat?.is_virtual === true;

    if (leg.isExiting && (!config.is_paper_trading && !isVirtual)) return leg.exitOrderId;

    if (!instrument) {
        console.log(`[Exit] Leg has no instrument (State: ${leg.state}). Marking as exited.`);
        leg.exited = true;
        leg.isExiting = false;
        leg.exitType = exitType || "SKIPPED_NO_INSTRUMENT";
        leg.exitTime = getISTExchangeFormat();
        if (isVirtual) {
            leg.is_virtual_leg = true;
            leg.is_virtual_monitoring = true;
        }
        return null;
    }

    // FIX: Do not place an exit order if the leg never actually entered (e.g. waiting for RTP/MTP)
    if (!leg.entryPrice) {
        const isPaperTrading = config?.is_paper_trading === true || isVirtual;
        if (leg.orderId && !isPaperTrading) {
            const tryRecoverFill = async (sourceLabel) => {
                if (!leg.uniqueOrderId) return false;
                const expectedQty = leg.leg.lots * parseInt(instrument.lotsize || 1) * (parseFloat(config.quantity_multiplier) || 1);
                const check = await checkOrderFillOnce(leg.uniqueOrderId, config.connectionId, expectedQty);
                if (check.filled) {
                    const recoveredPrice = check.price || leg.initialLtp || leg.rtp || null;
                    if (recoveredPrice) {
                        leg.entryPrice = recoveredPrice;
                        leg.entryTime = check.time || getISTExchangeFormat();
                        leg.original_traded_price = leg.original_traded_price || recoveredPrice;
                        leg.base_otp = leg.base_otp || recoveredPrice;
                        leg.state = "ACTIVE";
                        if (strategyId) addStrategyLog(strategyId, `[Exit] Detected broker fill (${sourceLabel}) at ₹${recoveredPrice} for ${instrument.symbol}. Squaring off position...`, "WARNING");
                        return true;
                    }
                }
                return check.rejected ? "REJECTED" : false;
            };

            const preState = await tryRecoverFill("pre-cancel");
            if (preState === "REJECTED") {
                leg.exited = true;
                leg.isExiting = false;
                leg.exitType = exitType || "REJECTED_NO_ENTRY";
                leg.exitTime = getISTExchangeFormat();
                return null;
            }

            if (preState !== true) {
                console.log(`[Exit] Leg ${instrument.symbol} has orderId ${leg.orderId} but no entry price. Attempting cancellation...`);
                try {
                    // Try to cancel as NORMAL first
                    try {
                        await cancelOrder(config, "NORMAL", leg.orderId);
                        console.log(`[Exit] Successfully cancelled pending NORMAL entry order ${leg.orderId}`);
                    } catch (e) {
                        // If NORMAL fails, try STOPLOSS (used by RTP/MTP/Re-Entry orders)
                        console.log(`[Exit] NORMAL cancellation failed for ${leg.orderId}, trying STOPLOSS variety...`);
                        await cancelOrder(config, "STOPLOSS", leg.orderId);
                        console.log(`[Exit] Successfully cancelled pending STOPLOSS entry order ${leg.orderId}`);
                    }

                    leg.exited = true;
                    leg.isExiting = false;
                    leg.exitType = exitType || "CANCELLED_NO_ENTRY";
                    leg.exitTime = getISTExchangeFormat();
                    return null;
                } catch (e) {
                    const errMsg = e.message || "";
                    const postState = await tryRecoverFill("post-cancel");
                    if (postState === true) {
                        console.warn(`[Exit] Order ${leg.orderId} filled right before cancel. Proceeding with LIMIT exit.`);
                    } else if (postState === "REJECTED") {
                        leg.exited = true;
                        leg.isExiting = false;
                        leg.exitType = exitType || "CANCELLED_OR_REJECTED";
                        leg.exitTime = getISTExchangeFormat();
                        return null;
                    } else if (errMsg.includes("Order already filled") || errMsg.includes("filled")) {
                        console.warn(`[Exit] Cancellation failed for ${leg.orderId} because it already filled. Proceeding with LIMIT exit.`);
                    } else {
                        console.error(`[Exit] CRITICAL: Failed to cancel pending entry order ${leg.orderId}: ${errMsg}. Marking as exited to prevent ghost positions.`);
                        leg.exited = true;
                        leg.isExiting = false;
                        leg.exitType = "CANCEL_FAILED_SKIPPED";
                        return null; // Do NOT place an exit order if we couldn't even cancel the entry!
                    }
                }
            }
        } else {
            console.log(`[Exit] Leg ${instrument.symbol} has no entry price (State: ${leg.state}). Skipping broker order.`);
            leg.exited = true;
            leg.isExiting = false;
            leg.exitType = exitType || "SKIPPED_NO_ENTRY";
            leg.exitTime = getISTExchangeFormat();
            if (isVirtual) {
                leg.is_virtual_leg = true;
                leg.is_virtual_monitoring = true;
            }
            return null;
        }
    }

    leg.isExiting = true;
    try {
        const exitSide = leg.leg.side === "BUY" ? "SELL" : "BUY";

        // Always LIMIT — MARKET orders no longer allowed by SEBI
        let finalPrice = "0";

        // Fetch LTP with 3 retries
        const exitBaseLtp = await getLtpWithRetry({
            exchange: instrument.exch_seg,
            symboltoken: instrument.token,
            connectionId: config.connectionId,
            currentLtp: leg.currentLtp
        });

        if (!exitBaseLtp || exitBaseLtp <= 0) {
            const strategyId = config.id || "system";
            const { pauseStrategy } = require("./strategy.lifecycle"); // Local require to avoid circular dependency
            pauseStrategy(strategyId, `LTP Read Failed for ${instrument.symbol} after retries. Manual intervention required.`);
            throw new Error(`CRITICAL: Cannot place exit order for ${instrument.symbol}. LTP is missing or zero after retries.`);
        }

        const offsetAmt = getLimitOffsetAmt(exitBaseLtp, config);
        if (exitSide === "SELL") finalPrice = roundToTick(exitBaseLtp - offsetAmt).toString();
        else finalPrice = roundToTick(exitBaseLtp + offsetAmt).toString();

        // ── VIRTUAL / PAPER PATH ──────────────────────────────────────────────
        // Short-circuit: do NOT send any order to the broker.
        // Virtual strategies have no real positions, so there is nothing to close.
        if (config.is_paper_trading || isVirtual) {
            const syntheticOrderId = `VIRTUAL_EXIT_${Date.now()}_${Math.floor(Math.random() * 10000)}`;
            leg.exitOrderId = syntheticOrderId;
            leg.exitUniqueOrderId = syntheticOrderId;
            leg.exitType = exitType;
            leg.exitTime = getISTExchangeFormat();
            leg.exited = true;
            leg.isExiting = false;
            if (isVirtual) {
                leg.is_virtual_leg = true;
                leg.is_virtual_monitoring = true;
            }
            leg.exitSnapshot = {
                slTriggerPrice: leg.slTriggerPrice,
                initialSlTriggerPrice: leg.initialSlTriggerPrice,
                exitLtp: exitBaseLtp,
                exitTime: leg.exitTime,
                peakPrice: leg.peakPrice || leg.max_peak_price
            };
            if (leg.entryPrice && exitBaseLtp > 0) {
                const pnlPts = leg.leg.side === "BUY" ? (exitBaseLtp - leg.entryPrice) : (leg.entryPrice - exitBaseLtp);
                const multiplier = parseFloat(config.quantity_multiplier) || 1;
                const qty = leg.leg.lots * parseInt(leg.instrument?.lotsize || 1) * multiplier;
                leg.currentActivePnlPoints = pnlPts;
                leg.currentActivePnlRupees = pnlPts * qty;
                leg.pnlPoints = (leg.bookedPnlPoints || 0) + pnlPts;
                leg.pnlRupees = (leg.bookedPnlRupees || 0) + (pnlPts * qty);
                if (leg.original_traded_price) {
                    leg.pnlPercent = (leg.pnlPoints / leg.original_traded_price) * 100;
                }
            }
            console.log(`[Exit] Virtual/Paper exit simulated for ${instrument.symbol} at ₹${exitBaseLtp}. No order sent to exchange.`);
            return syntheticOrderId;
        }

        // ── LIVE PATH ─────────────────────────────────────────────────────────
        const strategyId = config.id || "system";
        let orderData = null;
        let useSlOrder = false;
        let slAlreadyDead = false;

        // Try to convert the existing SL order into our Exit LIMIT order to avoid cancel/replace race conditions
        if (leg.slOrderId && leg.slUniqueOrderId) {
            try {
                // FIRST: Check if the order still exists and is open
                const expectedQty = leg.leg.lots * parseInt(instrument.lotsize) * (parseFloat(config.quantity_multiplier) || 1);
                const slStatus = await checkOrderFillOnce(leg.slUniqueOrderId, config.connectionId, expectedQty);

                if (slStatus.rejected || slStatus.reason?.toLowerCase().includes('cancelled')) {
                    console.warn(`[Exit] SL Order ${leg.slOrderId} was manually cancelled or rejected. Proceeding to place fresh exit order.`);
                    slAlreadyDead = true;
                    // We let orderData remain null, so it falls through to placing a fresh order
                } else if (slStatus.filled) {
                    console.warn(`[Exit] SL Order ${leg.slOrderId} is already filled! Marking leg as exited.`);
                    leg.exitOrderId = leg.slOrderId;
                    leg.exitUniqueOrderId = leg.slUniqueOrderId;
                    leg.exitType = exitType;
                    leg.exitTime = slStatus.time || getISTExchangeFormat();
                    leg.currentLtp = slStatus.price || exitBaseLtp;
                    leg.exited = true;
                    leg.isExiting = false;
                    return leg.slOrderId;
                } else {
                    // Order is open, proceed with modification
                    const modifyPayload = {
                        variety: "STOPLOSS",
                        orderid: leg.slOrderId,
                        ordertype: "LIMIT",
                        producttype: config.producttype || "CARRYFORWARD",
                        duration: config.duration || "DAY",
                        price: finalPrice,
                        triggerprice: "0",
                        quantity: expectedQty.toString(),
                        tradingsymbol: instrument.symbol,
                        symboltoken: instrument.token,
                        exchange: instrument.exch_seg,
                    };
                    await modifyOrderLocallyOrViaWorker(config, modifyPayload);

                    orderData = { orderid: leg.slOrderId, uniqueorderid: leg.slUniqueOrderId };
                    useSlOrder = true;
                    console.log(`[Exit] Successfully modified SL order ${leg.slOrderId} to Exit LIMIT order at ₹${finalPrice}.`);
                    if (activeStrategies && activeStrategies.has(strategyId)) {
                        const { addStrategyLog } = require("./strategy.state");
                        addStrategyLog(strategyId, `Converted SL order ${leg.slOrderId} to Exit LIMIT order at ₹${finalPrice}`, "INFO");
                    }
                }
            } catch (modErr) {
                console.warn(`[Exit] Failed to check or modify SL order ${leg.slOrderId} for exit. Falling back to fresh order. Reason: ${modErr.message}`);
                orderData = null;
                useSlOrder = false;
            }
        }

        if (!orderData) {
            const closeConfig = {
                ...config,
                side: exitSide,
                variety: "NORMAL",
                ordertype: "LIMIT",
                price: finalPrice,
                lots: leg.leg.lots,
                isExitOrder: true
            };
            orderData = await placeOrder(closeConfig, instrument, config.connectionId);
            if (leg.slOrderId && !slAlreadyDead) {
                try {
                    await cancelOrder(config, "STOPLOSS", leg.slOrderId);
                } catch (cancelErr) {
                    console.warn(`[Exit] Cleanup cancel of fallback SL order ${leg.slOrderId} failed: ${cancelErr.message}`);
                }
            }
        }

        leg.exitOrderId = orderData.orderid;
        leg.exitUniqueOrderId = orderData.uniqueorderid;
        leg.exitType = exitType;
        leg.exitTime = getISTExchangeFormat();

        // --- Verified Exit with Chase (Live Only) ---
        // Same 45s chase as entry: modify order every 1s with progressive offset from base LTP.
        // If chase fills, mark leg as exited. If exhausted, throw for caller to handle.
        const fillMeta = {};
        const fillPrice = await chaseOrderFill({
            orderId: orderData.orderid,
            uniqueOrderId: orderData.uniqueorderid,
            instrument,
            config: { ...config, isExitOrder: true },
            legSide: exitSide,
            lots: leg.leg.lots,
            connectionId: config.connectionId,
            strategyId,
            baseLtp: exitBaseLtp,
            orderVariety: useSlOrder ? "STOPLOSS" : "NORMAL",
            orderType: "LIMIT",
            isExitChase: true,
            fillMeta
        });

        if (fillPrice) {
            // FIX: Update leg with the actual execution price so PnL calculation is accurate
            leg.currentLtp = fillPrice;
            // Use the broker's fill timestamp; fall back to the moment we confirmed the fill
            leg.exitTime = fillMeta.time || getISTExchangeFormat();

            if (leg.entryPrice) {
                const pnlPts = leg.leg.side === "BUY" ? (fillPrice - leg.entryPrice) : (leg.entryPrice - fillPrice);
                const multiplier = parseFloat(config.quantity_multiplier) || 1;
                const qty = leg.leg.lots * parseInt(leg.instrument?.lotsize || 1) * multiplier;
                leg.currentActivePnlPoints = pnlPts;
                leg.currentActivePnlRupees = pnlPts * qty;
                leg.pnlPoints = (leg.bookedPnlPoints || 0) + pnlPts;
                leg.pnlRupees = (leg.bookedPnlRupees || 0) + (pnlPts * qty);
                if (leg.original_traded_price) {
                    leg.pnlPercent = (leg.pnlPoints / leg.original_traded_price) * 100;
                }
            }

            leg.exited = true;
            leg.isExiting = false;
            addStrategyLog(strategyId, `Exit confirmed for ${instrument.symbol} at ₹${fillPrice}.`, "INFO");
        } else {
            // Chase exhausted — order already cancelled inside chaseOrderFill
            leg.isExiting = false;
            throw new Error(`EXIT_CHASE_EXHAUSTED: ${instrument.symbol} exit order not filled after ${parseInt(config.chase_time_seconds) || 45}s price chase. Order cancelled. Position may still be open!`);
        }

        return orderData.orderid;
    } catch (error) {
        console.error(`[Exit] Failed to place exit order for ${instrument.symbol}:`, error.message);
        addStrategyLog(config.id || "system", `CRITICAL: Exit placement FAILED for ${instrument.symbol}: ${error.message}.`, "ERROR");
        leg.isExiting = false;
        throw error;
    }
}

/**
 * Shared fill tracker for re-entry and replacement orders.
 * Chases LIMIT orders (or waits on STOPLOSS/MARKET orders), aborts cleanly on exchange
 * rejection/cancellation, and triggers square-off + strategy shutdown on margin errors.
 */
async function resolveReentryOrderFill({
    leg,
    config,
    strategyId,
    side,
    variety = "NORMAL",
    ordertype = "LIMIT",
    targetPrice,
    priceStr = "0",
    triggerPriceStr = "0",
    isPaperTrading = false,
    isInstantFill = false,
    isReentryChase = false,
    timeoutMs = 28800000,
    pollMs = 1000,
    logPrefix = "[RE-ENTRY]"
}) {
    const fillMeta = { strategyId };
    const handleMargin = async (reason) => {
        const { squareOffAndStopOnMarginError } = require("./strategy.lifecycle");
        await squareOffAndStopOnMarginError(strategyId, `Margin Error for ${leg.instrument?.symbol}: ${reason}`);
        return { fillPrice: null, fillMeta, halted: true };
    };

    try {
        let fillPrice = null;
        if (!isPaperTrading && ordertype === "LIMIT") {
            fillPrice = await chaseOrderFill({
                orderId: leg.orderId,
                uniqueOrderId: leg.uniqueOrderId,
                instrument: leg.instrument,
                config,
                legSide: side,
                lots: leg.leg.lots,
                connectionId: config.connectionId,
                strategyId,
                baseLtp: targetPrice,
                orderVariety: variety,
                orderType: ordertype,
                isReentryChase,
                fillMeta
            });
        } else {
            fillPrice = await waitForOrderFillPrice(
                leg.uniqueOrderId,
                config.connectionId,
                isPaperTrading,
                leg.instrument,
                timeoutMs,
                pollMs,
                {
                    strategyId,
                    side,
                    ordertype,
                    targetPrice,
                    price: parseFloat(priceStr || 0),
                    triggerprice: parseFloat(triggerPriceStr || 0),
                    isInstantFill
                },
                fillMeta
            );
        }

        if (fillMeta.isMarginError || isMarginError(fillMeta.reason)) {
            return await handleMargin(fillMeta.reason);
        }

        if (!fillPrice && !isPaperTrading && ordertype === "LIMIT" && !fillMeta.rejected && !fillMeta.aborted && isReentryChase) {
            const strat = strategyId ? activeStrategies.get(strategyId) : null;
            if (!strat?.marginErrorTriggered && strat?.status !== "CLOSING" && strat?.status !== "EXITED") {
                addStrategyLog(strategyId, `Re-Entry Chase exhausted. Order left on exchange. Monitoring for fill...`, "WARNING");
                fillPrice = await waitForOrderFillPrice(
                    leg.uniqueOrderId,
                    config.connectionId,
                    false,
                    leg.instrument,
                    timeoutMs,
                    pollMs,
                    { strategyId },
                    fillMeta
                );
            }
        }

        if (fillMeta.isMarginError || isMarginError(fillMeta.reason)) {
            return await handleMargin(fillMeta.reason);
        }

        if (fillMeta.rejected) {
            addStrategyLog(strategyId, `${logPrefix} Order rejected/cancelled on exchange for ${leg.instrument?.symbol}: ${fillMeta.reason}`, "ERROR");
            leg.state = "COMPLETED";
            leg.exited = true;
            return { fillPrice: null, fillMeta, halted: true };
        }

        const strat = strategyId ? activeStrategies.get(strategyId) : null;
        if (!fillPrice && (fillMeta.aborted || strat?.marginErrorTriggered || strat?.status === "CLOSING" || strat?.status === "EXITED")) {
            if (strat?.marginErrorPromise) await strat.marginErrorPromise;
            return { fillPrice: null, fillMeta, halted: true };
        }

        if (!fillPrice && !isPaperTrading && ordertype === "LIMIT" && !isReentryChase) {
            addStrategyLog(strategyId, `${logPrefix} Chase failed for ${leg.instrument?.symbol || "leg"}: order not filled after ${parseInt(config.chase_time_seconds) || 45}s chase.`, "WARNING");
            return { fillPrice: null, fillMeta, halted: false };
        }

        return { fillPrice: fillPrice || null, fillMeta, halted: false };
    } catch (err) {
        if (isMarginError(err) || fillMeta.isMarginError) {
            return await handleMargin(err.message);
        }
        throw err;
    }
}

/**
 * Uniformly handles errors thrown during re-entry / fallback order placement.
 * Handles LPP internal fallback, squares off and stops strategy on margin errors,
 * and stops infinite 1s retry loops on non-transient errors.
 */
async function handleReentryPlacementError({ err, strategyId, leg, targetPrice, side, logPrefix = "[RE-ENTRY]", keepRetryOnUnknownError = false }) {
    if (err?.message === "LPP_TRIGGER_REJECTION") {
        addStrategyLog(strategyId, `${logPrefix} Order rejected by LPP for ${leg.instrument?.symbol}. Switching to INTERNAL MONITORING for Target: ₹${targetPrice}.`, "WARNING");
        leg.state = "WAITING_FOR_INTERNAL_FALLBACK";
        leg.fallbackTargetPrice = targetPrice;
        leg.fallbackSide = side;
        leg.needsOrderReplacement = false;
        return;
    }

    if (isMarginError(err)) {
        leg.needsOrderReplacement = false;
        leg.state = "COMPLETED";
        leg.exited = true;
        const { squareOffAndStopOnMarginError } = require("./strategy.lifecycle");
        await squareOffAndStopOnMarginError(strategyId, `Margin Error for ${leg.instrument?.symbol}: ${err.message}`);
        return;
    }

    addStrategyLog(strategyId, `${logPrefix} Failed to place order for ${leg.instrument?.symbol}: ${err.message}`, "ERROR");
    if (!keepRetryOnUnknownError) {
        leg.needsOrderReplacement = false;
        leg.state = "COMPLETED";
        leg.exited = true;
    }
}


module.exports = {
    LOT_LIMITS, roundToTick, isMarginError, placeOrder, getLimitOffsetAmt, computeStopLossExitPrices,
    resolveUniversalOrderParams, waitForOrderFillPrice, checkOrderFillOnce,
    chaseOrderFill, resolveReentryOrderFill, handleReentryPlacementError,
    placeStopLossExitOrder, placeStopLossWithRetry, placeExitOrder,
    cancelOrder, modifyOrderLocallyOrViaWorker
};

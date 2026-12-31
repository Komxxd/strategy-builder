const { getLtpSecure } = require("./strategy.state");
const { findClosestPremiumInstrument, getLegStrikeSelection, findOptionInstrument, calculateSyntheticFuture, getATMStrike } = require("./strategy.instruments");
const { calculateMomentumTarget } = require("./strategy.momentum");
const { getISTTime, getISTExchangeFormat, isWithinSecondsOfExit } = require("./strategy.time");
const { computeStopLossExitPrices, getLimitOffsetAmt, resolveUniversalOrderParams } = require("./strategy.offset");
const { placeOrder, resolveReentryOrderFill, isMarginError } = require("./strategy.execution");
const { initializeLegTargetSync } = require("./strategy.pnl");

async function handleReentryAsap({ leg, config, strategyId, addStrategyLog }) {
    const isVirtual = config?.is_virtual === true || leg.is_virtual_leg === true;
    const isPaperTrading = config?.is_paper_trading === true || isVirtual;
    
    if (config?.exit_time && isWithinSecondsOfExit(getISTTime(), config.exit_time, 5)) {
        addStrategyLog(strategyId, `Skipping ASAP re-entry: within 5s of exit time (${config.exit_time})`, "INFO");
        return;
    }

    try {
        let indexToken = "99926000", indexExchange = "NSE";
        if (config.index === "BANKNIFTY") indexToken = "99926009";
        else if (config.index === "FINNIFTY") indexToken = "99926037";
        else if (config.index === "SENSEX") { indexToken = "99919000"; indexExchange = "BSE"; }

        const spotRes = await getLtpSecure({ exchange: indexExchange, symboltoken: indexToken, connectionId: config.connectionId });
        if (!spotRes.status || !spotRes.data?.fetched?.[0]) return;
        const spotPrice = spotRes.data.fetched[0].ltp;

        let targetInstrument = null;
        if (leg.leg.strike_criteria === 'CLOSEST_PREMIUM') {
            targetInstrument = await findClosestPremiumInstrument(config.index, leg.leg.option_type, leg.leg.premium, config.connectionId, leg.leg.expiry_type);
        } else if (leg.leg.strike_criteria === 'SYNTHETIC_FUTURE') {
            const sfPrice = await calculateSyntheticFuture(config.index, spotPrice, config.connectionId, leg.leg.expiry_type);
            const { targetStrike: sfStrike } = getLegStrikeSelection({ index: config.index, option_type: leg.leg.option_type, strike: leg.leg.strike, spotPrice: sfPrice });
            targetInstrument = await findOptionInstrument(config.index, leg.leg.option_type, sfStrike, leg.leg.expiry_type);
            addStrategyLog(strategyId, `[RE-ASAP] Synthetic Future = ₹${sfPrice.toFixed(2)} → Strike ${sfStrike}`, "INFO");
        } else {
            const { targetStrike } = getLegStrikeSelection({ index: config.index, option_type: leg.leg.option_type, strike: leg.leg.strike, spotPrice });
            targetInstrument = await findOptionInstrument(config.index, leg.leg.option_type, targetStrike, leg.leg.expiry_type);
        }

        if (!targetInstrument) {
            addStrategyLog(strategyId, `RE-ASAP: Could not find instrument for ${leg.leg.option_type}. Retrying...`, "ERROR");
            return;
        }

        leg.instrument = targetInstrument;
        const instLtpRes = await getLtpSecure({ exchange: targetInstrument.exch_seg, symboltoken: targetInstrument.token, connectionId: config.connectionId });
        const instLtp = instLtpRes.data?.fetched?.[0]?.ltp || 0;

        if (leg.leg.simple_mntm_enabled) {
            const mntmType = leg.leg.simple_mntm_type || "NORMAL";
            const isHighOrLow = mntmType === "HIGH" || mntmType === "LOW";
            const targetOnClose = isHighOrLow && !!leg.leg.simple_mntm_target_on_close;
            const roundedMntmTarget = targetOnClose ? null : calculateMomentumTarget(instLtp, leg.leg);
            leg.mntmTargetPrice = roundedMntmTarget;
            leg.base_otp = instLtp;
            leg.state = "WAITING_FOR_SIMPLE_MNTM";
            leg.committed_target = null;
            leg.committed_peak_price = null;
            leg.committed_low_price = null;
            leg.live_peak_price = (mntmType === "HIGH") ? instLtp : null;
            leg.live_low_price = (mntmType === "LOW") ? instLtp : null;
            leg.last_simple_mntm_minute = getISTTime().substring(0, 5);
            leg.last_commit_minute = null;
            leg.pending_simple_mntm_open_entry = null;
            leg.pending_reentry_open_entry = null;
            if (mntmType === "HIGH") {
                leg.max_peak_price = targetOnClose ? null : instLtp;
                leg.re_high_trigger_price = roundedMntmTarget;
                leg.rtp = roundedMntmTarget;
            } else if (mntmType === "LOW") {
                leg.max_low_price = targetOnClose ? null : instLtp;
                leg.re_low_trigger_price = roundedMntmTarget;
                leg.rtp = roundedMntmTarget;
            }
            if (targetOnClose) {
                addStrategyLog(strategyId, `[RE-ASAP] ${targetInstrument.symbol} re-entry #${leg.reentry_count} waiting for Momentum (${mntmType} Target on Close). Snapshot: ₹${instLtp}. Waiting for candle close...`, "INFO");
            } else {
                addStrategyLog(strategyId, `[RE-ASAP] ${targetInstrument.symbol} re-entry #${leg.reentry_count} waiting for Momentum (${mntmType}) @ ₹${leg.mntmTargetPrice}`, "INFO");
            }
        } else {
            if (isPaperTrading) {
                leg.entryPrice = instLtp;
                leg.entryTime = getISTExchangeFormat();
                leg.original_traded_price = instLtp;
                leg.state = "ACTIVE";
                leg.peakPrice = instLtp; 
                leg.tslReferencePrice = instLtp; 
                addStrategyLog(strategyId, `[RE-ASAP PAPER] ${targetInstrument.symbol} re-entered at ₹${instLtp}`, "INFO");
                const isSlEnabled = leg.leg.reentry_sl_enabled ? true : leg.leg.sl_enabled !== false;
                if (config.variety === "STOPLOSS" && isSlEnabled) {
                    const slType = leg.leg.reentry_sl_enabled && leg.leg.reentry_sl_type ? leg.leg.reentry_sl_type : (leg.leg.sl_type || "PERCENTAGE");
                    const slVal = leg.leg.reentry_sl_enabled ? leg.leg.reentry_sl_value : (leg.leg.stop_loss || 0);
                    const prices = computeStopLossExitPrices(leg.entryPrice, leg.leg.side, slType, slVal, getLimitOffsetAmt(leg.entryPrice, config), 'POINTS');
                    leg.slTriggerPrice = prices?.trigger;
                    leg.initialSlTriggerPrice = prices?.trigger;
                    leg.slLimitPrice = prices?.limit;
                }
                initializeLegTargetSync(leg, config, { isEntryMinute: true });
            } else {
                const offsetAmt = getLimitOffsetAmt(instLtp, config);
                const params = resolveUniversalOrderParams({ targetPrice: instLtp, currentLtp: instLtp, side: leg.leg.side, offset: offsetAmt });
                let orderRes = await placeOrder({ ...config, ...params, side: leg.leg.side, lots: leg.leg.lots }, targetInstrument, config.connectionId);
                
                if (!orderRes.uniqueorderid) {
                    addStrategyLog(strategyId, `[ERROR] Angel One API returned a partial response (missing Unique Order ID) for ${targetInstrument.symbol}. Retrying ASAP entry...`, "ERROR");
                    orderRes = await placeOrder({ ...config, ...params, side: leg.leg.side, lots: leg.leg.lots }, targetInstrument, config.connectionId);
                }

                leg.orderId = orderRes.orderid;
                leg.uniqueOrderId = orderRes.uniqueorderid;
                leg.state = "WAITING_FOR_FILL";
                addStrategyLog(strategyId, `[RE-ASAP LIVE] ${targetInstrument.symbol} re-entry #${leg.reentry_count} placed: ${params.ordertype} @ ${params.price}`, "INFO");
                
                if (leg.uniqueOrderId) {
                    addStrategyLog(strategyId, `[Success] Angel one API returned a full response for ${targetInstrument.symbol}.`, "INFO");
                } else {
                    addStrategyLog(strategyId, `[CRITICAL] Retry failed: Angel One API returned a partial response again for ${targetInstrument.symbol}.`, "ERROR");
                    leg.state = "ERROR";
                    return;
                }

                // Background tracker for Live Fill
                setTimeout(async () => {
                   const { placeStopLossWithRetry } = require("./strategy.execution");
                   try {
                       const { fillPrice, fillMeta, halted } = await resolveReentryOrderFill({
                           leg,
                           config,
                           strategyId,
                           side: leg.leg.side,
                           variety: params.variety || "NORMAL",
                           ordertype: params.ordertype,
                           targetPrice: instLtp,
                           priceStr: params.price,
                           triggerPriceStr: params.triggerprice,
                           isPaperTrading: false,
                           isInstantFill: true,
                           isReentryChase: false,
                           timeoutMs: 60000,
                           pollMs: 2000,
                           logPrefix: "[RE-ASAP LIVE]"
                       });
                       if (halted) return;

                       if (fillPrice) {
                           const fill = fillPrice;
                           leg.entryPrice = fillPrice;
                           leg.entryTime = fillMeta.time || getISTExchangeFormat();
                           leg.original_traded_price = fillPrice;
                           leg.peakPrice = fillPrice;
                           leg.tslReferencePrice = fillPrice;
                           leg.state = "ACTIVE";
                           addStrategyLog(strategyId, `[RE-ASAP LIVE] ${leg.instrument.symbol} re-entry #${leg.reentry_count} confirmed at ₹${fillPrice}`, "INFO");

                           const isSlEnabled = leg.leg.reentry_sl_enabled ? true : leg.leg.sl_enabled !== false;
                           if (config.variety === "STOPLOSS" && isSlEnabled) {
                               const slType = leg.leg.reentry_sl_enabled ? leg.leg.reentry_sl_type : (leg.leg.sl_type || "PERCENTAGE");
                               const slValue = leg.leg.reentry_sl_enabled ? leg.leg.reentry_sl_value : leg.leg.stop_loss;
                               
                               let slValueToUse = slValue;
                               if (leg.leg.reentry_sl_multiplier_entry_candle && leg.leg.reentry_sl_multiplier_value) {
                                   slValueToUse = slValue * parseFloat(leg.leg.reentry_sl_multiplier_value);
                                   leg.sl_multiplier_applied = true;
                               }

                               const slOrder = await placeStopLossWithRetry({
                                   baseConfig: config, legSide: leg.leg.side, entryPrice: leg.entryPrice, instrument: leg.instrument, lots: leg.leg.lots,
                                   slType: slType, slValue: slValueToUse, slLimitMargin: getLimitOffsetAmt(leg.entryPrice, config),
                                   slLimitMarginType: config.entry_limit_offset_type || 'POINTS', connectionId: config.connectionId, strategyId: strategyId
                               });
                               const prices = computeStopLossExitPrices(leg.entryPrice, leg.leg.side, slType, slValueToUse, getLimitOffsetAmt(leg.entryPrice, config), config.entry_limit_offset_type || 'POINTS');
                               if (slOrder?.orderid) {
                                   leg.slOrderId = slOrder.orderid;
                                   leg.slUniqueOrderId = slOrder.uniqueorderid;
                               }
                               leg.slTriggerPrice = prices?.trigger;
                               leg.initialSlTriggerPrice = prices?.trigger;
                               leg.slLimitPrice = prices?.limit;
                           }
                           initializeLegTargetSync(leg, config, { isEntryMinute: true });
                       }
                   } catch (e) {
                        addStrategyLog(strategyId, `[RE-ASAP LIVE] Fill tracking failed for ${leg.instrument?.symbol}: ${e.message}`, "ERROR");
                   }
                }, 1000);
            }
        }
    } catch (e) {
        console.error("RE-ASAP Handler Error", e);
        if (isMarginError(e)) {
            leg.state = "COMPLETED";
            leg.exited = true;
            const { squareOffAndStopOnMarginError } = require("./strategy.lifecycle");
            await squareOffAndStopOnMarginError(strategyId, `Margin Error in RE-ASAP for ${leg.instrument?.symbol || "leg"}: ${e.message}`);
        }
    }
}

module.exports = {
    handleReentryAsap
};

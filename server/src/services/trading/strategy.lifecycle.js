/**
 * STRATEGY LIFECYCLE SERVICE
 * ==========================
 * This service is the "brain" that manages the state transitions of a trade leg.
 * It is primarily responsible for what happens AFTER a trade is closed (Stop-Loss or Target).
 * 
 * Flow:
 * 1. A leg hits its Stop-Loss (detected by strategy.monitor.js).
 * 2. This service is called via `handleLegStopOut`.
 * 3. It records the final PnL (Profit/Loss).
 * 4. It decides which Re-Entry logic to trigger (RE-COST, RE-SL, RE-HIGH, etc.).
 */

const { getISTTime, getISTExchangeFormat } = require("./strategy.time");
const { addStrategyLog, activeStrategies, updateStrategyInMemory } = require("./strategy.state");
const { roundToTick, getLimitOffsetAmt, computeStopLossExitPrices } = require("./strategy.offset");
const { placeOrder, waitForOrderFillPrice, placeStopLossWithRetry, cancelOrder } = require("./strategy.execution");
const { initReentryConditionsLeg } = require("./strategy.reentry.conditions");

/**
 * Handles the complete "Exit" process of a single leg.
 * @param {Object} leg - The current trade leg being closed.
 * @param {String} exitType - Why the trade closed (e.g., 'STOPLOSS', 'SQUARE_OFF').
 * @param {Object} strategy - The parent strategy object.
 */
async function handleLegStopOut(leg, exitType, strategy, exchangeFillData = null) {
    const strategyId = strategy.id;
    const config = strategy.config;

    // STEP 1: If we have actual exchange fill data, use it for accurate PnL
    // The exchange fill price accounts for real slippage, unlike the WebSocket LTP.
    if (exchangeFillData?.exchangeFillPrice) {
        leg.currentLtp = exchangeFillData.exchangeFillPrice;
    }

    if (leg.entryPrice && leg.currentLtp) {
        const pnlPoints = leg.leg.side === "BUY"
            ? (leg.currentLtp - leg.entryPrice)
            : (leg.entryPrice - leg.currentLtp);
        const multiplier = parseFloat(config.quantity_multiplier) || 1;
        const quantity = leg.leg.lots * parseInt(leg.instrument?.lotsize || 1) * multiplier;
        leg.currentActivePnlPoints = pnlPoints;
        leg.currentActivePnlRupees = pnlPoints * quantity;
    }

    // STEP 2: Finalize the current leg's finances
    // We move any active profit/loss into the "Booked" bucket so it's permanently saved.
    leg.state = "COMPLETED";
    leg.exited = true;
    leg.exitType = exitType;
    leg.bookedPnlPoints = (leg.bookedPnlPoints || 0) + (leg.currentActivePnlPoints || 0);
    leg.bookedPnlRupees = (leg.bookedPnlRupees || 0) + (leg.currentActivePnlRupees || 0);
    leg.currentActivePnlPoints = 0;
    leg.currentActivePnlRupees = 0;

    // FIX: Update the display PnL properties to reflect the final booked amounts
    leg.pnlPoints = leg.bookedPnlPoints;
    leg.pnlRupees = leg.bookedPnlRupees;
    if (leg.original_traded_price) {
        leg.pnlPercent = (leg.pnlPoints / leg.original_traded_price) * 100;
    }

    // STEP 3: Create a snapshot for history
    // This allows the user to see exactly what happened in the past (Entry, Exit, and SL prices).
    let exitTime = exchangeFillData?.exchangeFillTime || getISTExchangeFormat();
    
    // We still need the HH:mm format for slHitMinute (used for SL re-entry block)
    const slHitMinute = getISTTime().substring(0, 5);

    const finalExitLtp = exchangeFillData?.exchangeFillPrice || leg.currentLtp;
    leg.exitSnapshot = {
        slTriggerPrice: leg.slTriggerPrice,
        initialSlTriggerPrice: leg.initialSlTriggerPrice,
        exitLtp: finalExitLtp,
        exitTime: exitTime,
        peakPrice: leg.peakPrice
    };
    leg.exitTime = exitTime;
    if (finalExitLtp) {
        leg.currentLtp = finalExitLtp;
    }

    // STEP 3: Clean up order IDs
    // We clear the SL order IDs because that order is now dead/executed.
    leg.slOrderId = null;
    leg.slUniqueOrderId = null;
    leg.slLimitPrice = null;
    leg.slTriggerPrice = null;
    leg.exchangeSlProcessed = true;

    addStrategyLog(strategyId, `Leg stopped out: ${leg.instrument?.symbol || 'Unknown'}. Reason: ${exitType}. PnL: ₹${(leg.pnlRupees || 0).toFixed(2)}`, exitType.includes("ERROR") ? "ERROR" : "INFO");

    /** 
     * LOGIC: RE-ASAP (Re-Entry As Soon As Possible)
     * If the user wants to jump back into the trade immediately after being kicked out.
     */
    if (leg.leg.re_asap_enabled && (leg.reentry_count < (leg.leg.re_asap_max_entries || 1))) {
        addStrategyLog(strategyId, `RE ASAP triggered for ${leg.instrument?.symbol || "leg"}. Re-calculating entry for reentry #${leg.reentry_count + 1}`, "INFO");

        const newLeg = {
            leg: { ...leg.leg },
            instrument: null, // We reset this so the system picks the best strike again
            orderId: `VU-ASAP-${Date.now()}`,
            uniqueOrderId: `VU-ASAP-${Date.now()}`,
            state: "WAITING_FOR_RE_ASAP", // Special state that tells the engine to enter immediately
            legIndex: leg.legIndex,
            exited: false,
            exitType: null,
            isExiting: false,
            entryPrice: null,
            currentLtp: null,
            last_tick_price: null,
            reentry_count: leg.reentry_count + 1,
            is_initial_leg: false,
            original_traded_price: 0,
            base_otp: 0,
            bookedPnlPoints: 0,
            bookedPnlRupees: 0,
            currentActivePnlPoints: 0,
            currentActivePnlRupees: 0,
            pnlPercent: 0,
            pnlPoints: 0,
            pnlRupees: 0,
            slOrderId: null,
            slUniqueOrderId: null,
            slTriggerPrice: null,
            slLimitPrice: null,
            slHitMinute: slHitMinute,
            exchangeSlProcessed: false,
            is_virtual_leg: config.is_virtual === true
        };
        strategy.legs.push(newLeg);
        return;
    }

    /**
     * LOGIC: RE-ENTRY CONDITIONS (Multiple OR / AND Conditions)
     * If multiple conditions (or condition block) are defined, evaluate them.
     */
    const reentryConds = (
        (Array.isArray(leg.leg?.reentry_conditions) && leg.leg.reentry_conditions.length > 0 ? leg.leg.reentry_conditions : null) ||
        (Array.isArray(leg.reentry_conditions) && leg.reentry_conditions.length > 0 ? leg.reentry_conditions : null) ||
        (Array.isArray(config?.legs?.[leg.legIndex]?.reentry_conditions) && config.legs[leg.legIndex].reentry_conditions.length > 0 ? config.legs[leg.legIndex].reentry_conditions : null) ||
        (Array.isArray(leg.reentry_conditions_state) && leg.reentry_conditions_state.length > 0 ? leg.reentry_conditions_state : null)
    );

    if (Array.isArray(reentryConds) && reentryConds.length > 0) {
        const maxReentry = leg.leg?.max_reentry !== undefined
            ? leg.leg.max_reentry
            : (leg.max_reentry !== undefined
                ? leg.max_reentry
                : (config?.legs?.[leg.legIndex]?.max_reentry !== undefined
                    ? config.legs[leg.legIndex].max_reentry
                    : (reentryConds[0]?.max_reentry || 1)));

        if (leg.reentry_count < maxReentry) {
            if (!leg.leg) leg.leg = {};
            leg.leg.reentry_conditions = reentryConds;
            leg.reentry_conditions = reentryConds;

            initReentryConditionsLeg({
                strategy,
                leg,
                config,
                strategyId,
                addStrategyLog,
                slHitMinute
            });
            return;
        }
    }

    /** 
     * LOGIC: RE-COST (Re-Entry at Entry Price)
     * This waits for the market to come back to your original entry price before re-buying/selling.
     */
    if (leg.leg.recost_enabled && (leg.reentry_count < (leg.leg.max_reentry || 1))) {
        const otp = leg.base_otp || leg.original_traded_price;
        const mode = leg.leg.recost_mode || "RECOST_PLUS_PCT";
        const val = leg.leg.recost_value || 0;
        let rtp = otp;

        if (mode === "RECOST_PLUS_PCT") rtp = otp + (otp * val / 100);
        else if (mode === "RECOST_PLUS_PTS") rtp = otp + val;
        else if (mode === "RECOST_MINUS_PCT") rtp = otp - (otp * val / 100);
        else if (mode === "RECOST_MINUS_PTS") rtp = otp - val;

        const newRtp = roundToTick(rtp);
        const currentLtp = leg.currentLtp || newRtp;
        const side = leg.leg.side;

        console.log(`[RE-COST] SL Hit for ${leg.instrument?.symbol}. Setting state to WAITING_FOR_MNTM. Target RTP=${newRtp}`);
        const mntmMode = leg.leg.recost_mntm_mode || "RECOST_PLUS_PCT";
        const mntmVal = leg.leg.recost_mntm_value || 0;
        let mntmMtp = newRtp;

        if (leg.leg.recost_mntm_enabled) {
            if (mntmMode === "RECOST_PLUS_PCT") mntmMtp = newRtp + (newRtp * mntmVal / 100);
            else if (mntmMode === "RECOST_PLUS_PTS") mntmMtp = newRtp + mntmVal;
            else if (mntmMode === "RECOST_MINUS_PCT") mntmMtp = newRtp - (newRtp * mntmVal / 100);
            else if (mntmMode === "RECOST_MINUS_PTS") mntmMtp = newRtp - mntmVal;
        }
        const finalMtp = roundToTick(mntmMtp);

        const newLeg = {
            leg: { ...leg.leg },
            instrument: { ...leg.instrument },
            orderId: null,
            uniqueOrderId: null,
            exitOrderId: null,
            state: "WAITING_FOR_MNTM",
            legIndex: leg.legIndex,
            exited: false,
            exitType: null,
            isExiting: false,
            entryPrice: null,
            currentLtp: currentLtp,
            last_tick_price: currentLtp,
            reentry_count: leg.reentry_count,
            is_initial_leg: false,
            original_traded_price: 0,
            base_otp: otp,
            recost_trigger_price: newRtp,
            bookedPnlPoints: 0,
            bookedPnlRupees: 0,
            currentActivePnlPoints: 0,
            currentActivePnlRupees: 0,
            currentActivePnlPercent: 0,
            pnlPercent: 0,
            pnlPoints: 0,
            pnlRupees: 0,
            slOrderId: null,
            slUniqueOrderId: null,
            slTriggerPrice: null,
            slLimitPrice: null,
            rtp: newRtp,
            mtp: leg.leg.recost_mntm_enabled ? finalMtp : null,
            slHitMinute: slHitMinute,
            exchangeSlProcessed: false,
            is_virtual_leg: config.is_virtual === true
        };
        strategy.legs.push(newLeg);
        return;
    }

    /** 
     * LOGIC: RE-SL (Re-Entry at Stop-Loss Price)
     * This waits for the market to come back to the price where you were just stopped out.
     * It's essentially "trying again" at the same price point.
     */
    if (leg.leg.resl_enabled && (leg.reentry_count < (leg.leg.max_reentry || 1))) {
        let newRtp;
        let finalMtp = null;
        let slPrice;
        
        if (leg.base_resl_rtp != null) {
            // Carry over the initial RTP & MTP for all subsequent re-entries
            newRtp = leg.base_resl_rtp;
            finalMtp = leg.base_resl_mtp;
            slPrice = leg.base_resl_sl_hit;
        } else {
            slPrice = leg.currentLtp || leg.exitSnapshot?.exitLtp; // Price where the FIRST SL hit
            const mode = leg.leg.resl_mode || "RESL_PLUS_PCT";
            const val = leg.leg.resl_value || 0;
            let rtp = slPrice;

            // RTP = Re-entry Trigger Price. 
            if (mode === "RESL_PLUS_PCT") rtp = slPrice + (slPrice * val / 100);
            else if (mode === "RESL_PLUS_PTS") rtp = slPrice + val;
            else if (mode === "RESL_MINUS_PCT") rtp = slPrice - (slPrice * val / 100);
            else if (mode === "RESL_MINUS_PTS") rtp = slPrice - val;

            newRtp = roundToTick(rtp);

            const mntmMode = leg.leg.resl_mntm_mode || "RESL_PLUS_PCT";
            const mntmVal = leg.leg.resl_mntm_value || 0;
            let mntmMtp = newRtp;
            
            if (leg.leg.resl_mntm_enabled) {
                // MTP = Momentum Target Price.
                if (mntmMode === "RESL_PLUS_PCT") mntmMtp = newRtp + (newRtp * mntmVal / 100);
                else if (mntmMode === "RESL_PLUS_PTS") mntmMtp = newRtp + mntmVal;
                else if (mntmMode === "RESL_MINUS_PCT") mntmMtp = newRtp - (newRtp * mntmVal / 100);
                else if (mntmMode === "RESL_MINUS_PTS") mntmMtp = newRtp - mntmVal;
                finalMtp = roundToTick(mntmMtp);
            }
        }

        const currentLtp = leg.currentLtp || newRtp;
        const side = leg.leg.side;

        console.log(`[RE-SL] SL Hit for ${leg.instrument?.symbol}. Setting state to WAITING_FOR_RESL_MNTM. Target Price=${newRtp}`);

        const newLeg = {
            leg: { ...leg.leg },
            instrument: { ...leg.instrument },
            orderId: null,
            uniqueOrderId: null,
            exitOrderId: null,
            state: "WAITING_FOR_RESL_MNTM", // State: Waiting for SL price to be hit again
            legIndex: leg.legIndex,
            exited: false,
            exitType: null,
            isExiting: false,
            entryPrice: null,
            currentLtp: currentLtp,
            last_tick_price: currentLtp,
            reentry_count: leg.reentry_count,
            is_initial_leg: false,
            original_traded_price: 0,
            base_otp: leg.base_otp || leg.original_traded_price, slHitMinute: slHitMinute,
            base_resl_rtp: newRtp,
            base_resl_mtp: finalMtp,
            base_resl_sl_hit: slPrice,
            resl_trigger_price: newRtp,
            bookedPnlPoints: 0,
            bookedPnlRupees: 0,
            currentActivePnlPoints: 0,
            currentActivePnlRupees: 0,
            currentActivePnlPercent: 0,
            pnlPercent: 0,
            pnlPoints: 0,
            pnlRupees: 0,
            slOrderId: null,
            slUniqueOrderId: null,
            slTriggerPrice: null,
            slLimitPrice: null,
            rtp: newRtp,
            mtp: finalMtp,
            exchangeSlProcessed: false,
            is_virtual_leg: config.is_virtual === true
        };
        strategy.legs.push(newLeg);
        return;
    }


    /** 
     * LOGIC: RE-HIGH (Re-Entry at New High)
     * This waits for the market to make a new "Highest Price" after the SL hit,
     * and re-enters when the price drops back from that high by a certain amount.
     */
    if (leg.leg.rehigh_enabled && (leg.reentry_count < (leg.leg.max_reentry || 1))) {
        const peakPrice = leg.currentLtp || leg.original_traded_price;
        const currentLtp = leg.currentLtp || peakPrice;

        let triggerPrice = peakPrice;
        const mode = leg.leg.rehigh_mode || 'REHIGH_MINUS_PTS';
        const val = leg.leg.rehigh_value || 0;
        // We calculate the initial trigger price based on the high reached at the moment of SL hit.
        if (mode === 'REHIGH_MINUS_PCT') triggerPrice = peakPrice - (peakPrice * val / 100);
        else if (mode === 'REHIGH_MINUS_PTS') triggerPrice = peakPrice - val;
        triggerPrice = roundToTick(triggerPrice);

        const rtpOnClose = leg.leg.rehigh_rtp_on_close;
        const committedRtp = rtpOnClose ? triggerPrice : undefined;

        addStrategyLog(strategyId, `[RE-HIGH] SL Hit for ${leg.instrument?.symbol}. PEAK: ₹${peakPrice} | RTP: ₹${triggerPrice}${rtpOnClose ? ' (Committed on SL Hit)' : ''} | MTP: ${leg.leg.rehigh_mntm_enabled ? 'Calculating...' : 'N/A'}`, "INFO");
        const newLeg = {
            leg: { ...leg.leg },
            instrument: { ...leg.instrument },
            orderId: null,
            uniqueOrderId: null,
            exitOrderId: null,
            state: "WAITING_FOR_RE_HIGH", // State: Tracking for higher peaks and entry bounce
            legIndex: leg.legIndex,
            exited: false,
            exitType: null,
            isExiting: false,
            entryPrice: null,
            currentLtp: currentLtp,
            last_tick_price: currentLtp,
            reentry_count: leg.reentry_count,
            is_initial_leg: false,
            original_traded_price: 0,
            base_otp: leg.base_otp || leg.original_traded_price, slHitMinute: slHitMinute,
            re_high_trigger_price: triggerPrice,
            max_peak_price: peakPrice,
            live_peak_price: peakPrice,
            committed_peak_price: rtpOnClose ? peakPrice : undefined,
            final_peak_reached: leg.final_peak_reached || 0, // Carry over if exists
            bookedPnlPoints: 0,
            bookedPnlRupees: 0,
            currentActivePnlPoints: 0,
            currentActivePnlRupees: 0,
            currentActivePnlPercent: 0,
            pnlPercent: 0,
            pnlPoints: 0,
            pnlRupees: 0,
            slOrderId: null,
            slUniqueOrderId: null,
            slTriggerPrice: null,
            slLimitPrice: null,
            rtp: triggerPrice,
            committed_rtp: committedRtp,
            last_track_minute: null,
            last_commit_minute: null,
            prev_committed_rtp: undefined,
            mtp: null,
            exchangeSlProcessed: false,
            is_virtual_leg: config.is_virtual === true
        };
        strategy.legs.push(newLeg);
        return;
    }

    /** 
     * LOGIC: RE-LOW (Re-Entry at New Low)
     * The opposite of RE-HIGH. This waits for the market to make a new "Lowest Price" after the SL hit,
     * and re-enters when the price bounces back up from that low.
     */
    if (leg.leg.relow_enabled && (leg.reentry_count < (leg.leg.max_reentry || 1))) {
        const currentLtp = leg.currentLtp || leg.original_traded_price;
        const lowPrice = currentLtp;

        let triggerPrice = lowPrice;
        const mode = leg.leg.relow_mode || 'RELOW_PLUS_PTS';
        const val = leg.leg.relow_value || 0;

        if (mode === 'RELOW_PLUS_PCT') triggerPrice = lowPrice + (lowPrice * val / 100);
        else if (mode === 'RELOW_PLUS_PTS') triggerPrice = lowPrice + val;
        else if (mode === 'RELOW_MINUS_PCT') triggerPrice = lowPrice - (lowPrice * val / 100);
        else if (mode === 'RELOW_MINUS_PTS') triggerPrice = lowPrice - val;
        triggerPrice = roundToTick(triggerPrice);

        const rtpOnClose = leg.leg.relow_rtp_on_close;
        const committedRtp = rtpOnClose ? triggerPrice : undefined;

        addStrategyLog(strategyId, `[RE-LOW] SL Hit for ${leg.instrument?.symbol}. LOW: ₹${lowPrice} | RTP: ₹${triggerPrice}${rtpOnClose ? ' (Committed on SL Hit)' : ''} | MTP: ${leg.leg.relow_mntm_enabled ? 'Calculating...' : 'N/A'}`, "INFO");
        const newLeg = {
            leg: { ...leg.leg },
            instrument: { ...leg.instrument },
            orderId: null,
            uniqueOrderId: null,
            exitOrderId: null,
            state: "WAITING_FOR_RE_LOW", // State: Tracking for lower lows and entry bounce
            legIndex: leg.legIndex,
            exited: false,
            exitType: null,
            isExiting: false,
            entryPrice: null,
            currentLtp: currentLtp,
            last_tick_price: currentLtp,
            reentry_count: leg.reentry_count,
            is_initial_leg: false,
            original_traded_price: 0,
            base_otp: leg.base_otp || leg.original_traded_price, slHitMinute: slHitMinute,
            re_low_trigger_price: triggerPrice,
            max_low_price: lowPrice,
            live_low_price: lowPrice,
            committed_low_price: rtpOnClose ? lowPrice : undefined,
            final_low_reached: leg.final_low_reached || 0, // Carry over if exists
            bookedPnlPoints: 0,
            bookedPnlRupees: 0,
            currentActivePnlPoints: 0,
            currentActivePnlRupees: 0,
            currentActivePnlPercent: 0,
            pnlPercent: 0,
            pnlPoints: 0,
            pnlRupees: 0,
            slOrderId: null,
            slUniqueOrderId: null,
            slTriggerPrice: null,
            slLimitPrice: null,
            rtp: triggerPrice,
            committed_rtp: committedRtp,
            last_track_minute: null,
            last_commit_minute: null,
            prev_committed_rtp: undefined,
            mtp: null,
            exchangeSlProcessed: false,
            is_virtual_leg: config.is_virtual === true
        };
        strategy.legs.push(newLeg);
        return;
    }
    if (leg.leg.lazy_leg_enabled && leg.leg.lazy_leg) {
        addStrategyLog(strategyId, `Lazy Leg triggered after ${leg.instrument?.symbol || "leg"} stop-out. Initializing lazy leg...`, "INFO");

        const newLeg = {
            leg: { ...leg.leg.lazy_leg },
            instrument: null,
            orderId: null,
            uniqueOrderId: null,
            state: "WAITING_FOR_LAZY",
            legIndex: leg.legIndex,
            exited: false,
            exitType: null,
            isExiting: false,
            entryPrice: null,
            currentLtp: null,
            last_tick_price: null,
            reentry_count: 0,
            is_initial_leg: false,
            is_lazy_leg: true,
            original_traded_price: 0,
            base_otp: 0,
            bookedPnlPoints: 0,
            bookedPnlRupees: 0,
            currentActivePnlPoints: 0,
            currentActivePnlRupees: 0,
            pnlPercent: 0,
            pnlPoints: 0,
            pnlRupees: 0,
            slOrderId: null,
            slUniqueOrderId: null,
            slTriggerPrice: null,
            slLimitPrice: null,
            slHitMinute: slHitMinute,
            exchangeSlProcessed: false,
            is_virtual_leg: config.is_virtual === true
        };
        strategy.legs.push(newLeg);
    } else {
        console.log(`[RE-COST/LAZY] Leg ${leg.instrument?.symbol} fully stopped out and completed.`);
    }
}

function pauseStrategy(strategyId, reason) {
    const strategy = activeStrategies.get(strategyId);
    if (!strategy) return;

    strategy.status = "PAUSED";
    strategy.error = reason;
    if (strategy.interval) {
        clearInterval(strategy.interval);
        strategy.interval = null;
    }

    addStrategyLog(strategyId, `Strategy PAUSED: ${reason}. Manual intervention required.`, "CRITICAL");
    updateStrategyInMemory(strategyId, {
        status: "PAUSED",
        error: reason,
        pnlPercent: strategy.pnlPercent || 0,
        totalPnlRupees: strategy.totalPnlRupees || 0,
        totalOriginalValue: strategy.totalOriginalValue || 0,
        legs: strategy.legs,
        _pausedAt: new Date().toISOString()
    });

    const marketSocketService = require("../marketSocket.service");
    marketSocketService.sendAlertToUser(strategy.user_id, `Strategy PAUSED — ${reason}`, "error", strategyId);
}

/**
 * Final check before marking strategy as EXITED:
 * Checks whether any pending orders remain for this strategy on the broker or in memory.
 * If none are left, logs "No extra pending orders found, marking EXITED".
 * If any are left, logs "Extra pending order found.", cancels them, and properly exits.
 */
async function checkAndCleanPendingOrdersBeforeExit(strategyId, strategy) {
    if (!strategy) return;
    if (strategy._exitCheckDone) return;
    strategy._exitCheckDone = true;

    const config = strategy.config || {};
    const isVirtual = config?.is_virtual === true || strategy?.is_virtual === true;
    const isPaperTrading = config?.is_paper_trading === true || isVirtual;

    // Collect all known exit order IDs so we never attempt to cancel completed exit orders
    const exitOrderIds = new Set();
    if (strategy.exitOrderId) {
        if (Array.isArray(strategy.exitOrderId)) {
            strategy.exitOrderId.forEach(id => id && exitOrderIds.add(String(id)));
        } else {
            exitOrderIds.add(String(strategy.exitOrderId));
        }
    }

    const legs = Array.isArray(strategy.legs) ? strategy.legs : [];
    for (const leg of legs) {
        if (leg.exitOrderId) {
            if (Array.isArray(leg.exitOrderId)) {
                leg.exitOrderId.forEach(id => id && exitOrderIds.add(String(id)));
            } else {
                exitOrderIds.add(String(leg.exitOrderId));
            }
        }
    }

    // Collect all order IDs known to have been placed by this strategy
    const knownOrderIds = new Set();
    if (strategy.allOrderIds) {
        for (const id of strategy.allOrderIds) {
            if (id) knownOrderIds.add(String(id));
        }
    }
    for (const leg of legs) {
        if (leg.slOrderId) knownOrderIds.add(String(leg.slOrderId));
        if (leg.orderId) knownOrderIds.add(String(leg.orderId));
    }

    // HARD ISOLATION GUARD: Collect all order IDs that belong to ANY OTHER active strategy.
    // We must NEVER touch, modify, or cancel orders belonging to other running strategies!
    const otherActiveOrderIds = new Set();
    const otherActiveTags = new Set();
    const { activeStrategies } = require("./strategy.state");
    if (activeStrategies && activeStrategies.size > 0) {
        for (const [otherId, otherStrat] of activeStrategies.entries()) {
            if (otherId === strategyId || !otherStrat) continue;
            const otherTag = String(otherId).replace(/[^a-zA-Z0-9_-]/g, "").slice(0, 20);
            if (otherTag) otherActiveTags.add(otherTag);

            if (otherStrat.allOrderIds) {
                for (const id of otherStrat.allOrderIds) {
                    if (id) otherActiveOrderIds.add(String(id));
                }
            }
            if (Array.isArray(otherStrat.legs)) {
                for (const otherLeg of otherStrat.legs) {
                    if (otherLeg.slOrderId) otherActiveOrderIds.add(String(otherLeg.slOrderId));
                    if (otherLeg.orderId) otherActiveOrderIds.add(String(otherLeg.orderId));
                    if (otherLeg.exitOrderId) {
                        if (Array.isArray(otherLeg.exitOrderId)) {
                            otherLeg.exitOrderId.forEach(id => id && otherActiveOrderIds.add(String(id)));
                        } else {
                            otherActiveOrderIds.add(String(otherLeg.exitOrderId));
                        }
                    }
                }
            }
            if (otherStrat.exitOrderId) {
                if (Array.isArray(otherStrat.exitOrderId)) {
                    otherStrat.exitOrderId.forEach(id => id && otherActiveOrderIds.add(String(id)));
                } else {
                    otherActiveOrderIds.add(String(otherStrat.exitOrderId));
                }
            }
        }
    }

    const expectedTag = strategyId ? String(strategyId).replace(/[^a-zA-Z0-9_-]/g, "").slice(0, 20) : "";
    const extraPendingOrders = [];

    // Live trading: check broker order book directly from Angel One
    if (!isPaperTrading && config?.connectionId) {
        try {
            const { getAuthorizedInstance } = require("../../config/smartapi");
            const api = await getAuthorizedInstance(config.connectionId);
            const book = await api.getOrderBook();
            if (book?.status && Array.isArray(book.data)) {
                const pendingStatuses = [
                    "open",
                    "trigger pending",
                    "pending",
                    "modify pending",
                    "modify validation pending",
                    "after market order req received"
                ];

                for (const order of book.data) {
                    const id = String(order.orderid || "");
                    if (!id) continue;
                    // Never touch exit orders of this strategy
                    if (exitOrderIds.has(id)) continue;
                    // HARD GUARD: Never touch orders belonging to any other active strategy
                    if (otherActiveOrderIds.has(id)) continue;

                    const status = (order.orderstatus || order.status || "").toLowerCase();
                    if (!pendingStatuses.includes(status)) continue;

                    const orderTag = String(order.ordertag || "").trim();
                    // If order has an explicit ordertag from another running strategy, skip it
                    if (orderTag && otherActiveTags.has(orderTag)) continue;
                    if (orderTag && expectedTag && orderTag !== expectedTag) continue;

                    const isKnownId = knownOrderIds.has(id);
                    const isTagMatch = Boolean(expectedTag && orderTag && orderTag === expectedTag);
                    const isLegSl = legs.some(l => l.slOrderId && String(l.slOrderId) === id);

                    // An order is only considered this strategy's pending order if:
                    // 1) It has our strategy's ordertag, OR
                    // 2) Its ID is in this strategy's known order IDs or leg SL IDs.
                    // (We DO NOT match purely on symboltoken to prevent cancelling other strategies with the same strike!)
                    if (isKnownId || isTagMatch || isLegSl) {
                        extraPendingOrders.push({
                            orderid: id,
                            variety: order.variety || "STOPLOSS",
                            symbol: order.tradingsymbol || "leg"
                        });
                    }
                }
            }
        } catch (bookErr) {
            console.warn(`[Exit Check] Failed to fetch order book for strategy ${strategyId}: ${bookErr.message}`);
        }
    }

    // In-memory fallback (if broker order book query failed or in case of local leg order tracking)
    for (const leg of legs) {
        if (leg.slOrderId) {
            const slIdStr = String(leg.slOrderId);
            if (!exitOrderIds.has(slIdStr) && !otherActiveOrderIds.has(slIdStr) && !extraPendingOrders.some(o => o.orderid === slIdStr)) {
                extraPendingOrders.push({
                    orderid: slIdStr,
                    variety: "STOPLOSS",
                    symbol: leg.instrument?.symbol || "leg"
                });
            }
        }
        if (leg.orderId && !leg.entryPrice && !leg.exited) {
            const ordIdStr = String(leg.orderId);
            if (!exitOrderIds.has(ordIdStr) && !otherActiveOrderIds.has(ordIdStr) && !extraPendingOrders.some(o => o.orderid === ordIdStr)) {
                extraPendingOrders.push({
                    orderid: ordIdStr,
                    variety: "NORMAL",
                    symbol: leg.instrument?.symbol || "leg"
                });
            }
        }
    }

    // De-duplicate extra pending orders by orderid
    const uniquePending = [];
    const seen = new Set();
    for (const ord of extraPendingOrders) {
        if (!seen.has(ord.orderid)) {
            seen.add(ord.orderid);
            uniquePending.push(ord);
        }
    }

    if (uniquePending.length === 0) {
        addStrategyLog(strategyId, "No extra pending orders found, marking EXITED", "INFO");
    } else {
        addStrategyLog(strategyId, "Extra pending order found.", "WARNING");
        for (const ord of uniquePending) {
            try {
                await cancelOrder(config, ord.variety || "STOPLOSS", ord.orderid);
                addStrategyLog(strategyId, `Cancelled extra pending order ${ord.orderid} (${ord.symbol}) [${ord.variety}].`, "INFO");
            } catch (err) {
                try {
                    await cancelOrder(config, "NORMAL", ord.orderid);
                    addStrategyLog(strategyId, `Cancelled extra pending order ${ord.orderid} (${ord.symbol}) [NORMAL].`, "INFO");
                } catch (err2) {
                    addStrategyLog(strategyId, `Failed to cancel extra pending order ${ord.orderid}: ${err.message}`, "ERROR");
                }
            }
        }
    }
}

function stopStrategy(strategyId, reason, extraUpdates = {}) {
    const strategy = activeStrategies.get(strategyId);
    if (!strategy) return;

    if (!strategy._exitCheckDone) {
        checkAndCleanPendingOrdersBeforeExit(strategyId, strategy).catch(e => {
            console.error(`[stopStrategy] Pending order check failed:`, e.message);
        });
    }

    strategy.status = "EXITED";
    strategy.error = reason;
    if (strategy.interval) {
        clearInterval(strategy.interval);
        strategy.interval = null;
    }

    addStrategyLog(strategyId, `Strategy CLOSED: ${reason}.`, "CRITICAL");
    updateStrategyInMemory(strategyId, {
        status: "EXITED",
        error: reason,
        final_pnl_percent: strategy.pnlPercent || 0,
        pnlPercent: strategy.pnlPercent || 0,
        totalPnlRupees: strategy.totalPnlRupees || 0,
        totalOriginalValue: strategy.totalOriginalValue || 0,
        legs: strategy.legs,
        _closedAt: new Date().toISOString(),
        ...extraUpdates
    });

    const marketSocketService = require("../marketSocket.service");
    marketSocketService.sendAlertToUser(strategy.user_id, `Strategy CLOSED — ${reason}`, "error", strategyId);
}

/**
 * Handles any synchronous or asynchronous broker margin error on a strategy:
 * cancels pending entry/SL orders, squares off all already-filled positions
 * across all legs, and stops the strategy cleanly.
 * Idempotent per strategy so concurrent leg rejections collapse into one square-off.
 */
async function squareOffAndStopOnMarginError(strategyId, reason) {
    const strategy = activeStrategies.get(strategyId);
    if (!strategy) return false;

    if (strategy.marginErrorPromise) {
        return await strategy.marginErrorPromise;
    }

    const cleanReason = reason || "Broker reported insufficient margin / funds";
    strategy.marginErrorTriggered = true;
    strategy.entryAttempted = true;
    strategy.exitAttempted = true;

    if (strategy.interval) {
        clearInterval(strategy.interval);
        strategy.interval = null;
    }

    // Use transitional status while squaring off so exit chase loops still run cleanly
    if (strategy.status !== "EXITED") {
        strategy.status = "CLOSING";
    }

    addStrategyLog(strategyId, `MARGIN ERROR DETECTED: ${cleanReason}. Initiating immediate square-off and strategy shutdown...`, "CRITICAL");

    strategy.marginErrorPromise = (async () => {
        try {
            // Wait for any in-flight parallel initial placement RPCs so all placed orderIds are in strategy.legs
            if (strategy._pendingEntryPlacementPromise) {
                try {
                    await strategy._pendingEntryPlacementPromise;
                } catch (_) {
                    // Individual errors are handled via legs cleanup below
                }
            }

            const { placeExitOrder } = require("./strategy.execution");
            const legs = Array.isArray(strategy.legs) ? strategy.legs : [];
            const legsToClose = legs.filter(l => !l.exited);
            const exitConfig = { ...(strategy.config || {}), id: strategy.config?.id || strategyId };

            if (legsToClose.length > 0) {
                addStrategyLog(strategyId, `[Margin Shutdown] Squaring off / cancelling ${legsToClose.length} active or pending leg(s)...`, "CRITICAL");
                await Promise.allSettled(legsToClose.map(async (leg) => {
                    try {
                        await placeExitOrder({
                            config: exitConfig,
                            leg,
                            instrument: leg.instrument,
                            exitType: "MARGIN_ERROR_SQ_OFF"
                        });
                    } catch (exitErr) {
                        addStrategyLog(strategyId, `[Margin Shutdown] CRITICAL: Failed to square off ${leg.instrument?.symbol || "leg"}: ${exitErr.message}`, "CRITICAL");
                    }
                }));
            }

            if (strategy.totalPnlRupees == null && legs.length > 0) {
                strategy.totalPnlRupees = legs.reduce((sum, l) => sum + (Number(l.pnlRupees || l.bookedPnlRupees || 0)), 0);
            }
            await checkAndCleanPendingOrdersBeforeExit(strategyId, strategy);
        } finally {
            stopStrategy(strategyId, cleanReason, { exit_type: "MARGIN_ERROR_SQ_OFF" });
        }
        return true;
    })();

    return await strategy.marginErrorPromise;
}

async function squareOffStrategy(strategyId, userId) {
    const { activeStrategies, addStrategyLog, updateStrategyInMemory } = require("./strategy.state");
    const { getAuthorizedInstance } = require("../../config/smartapi");
    const { placeExitOrder } = require("./strategy.execution");
    const { pauseStrategy } = require("./strategy.lifecycle");

    const strategy = activeStrategies.get(strategyId);
    if (!strategy) throw new Error("Strategy not found");
    if (userId && strategy.user_id !== userId) throw new Error("Unauthorized access to this strategy");

    // FIX: Allow square off from WAITING status (abort before entry).
    // Previously only IN_POSITION was allowed, which meant users couldn't abort
    // a strategy that was waiting for entry time or had failed to enter.
    if (!["IN_POSITION", "WAITING"].includes(strategy.status)) {
        throw new Error(`Strategy must be in IN_POSITION or WAITING to be squared off. Current: ${strategy.status}`);
    }

    if (strategy.exitAttempted) throw new Error('Exit already in progress');
    strategy.exitAttempted = true;

    // CASE A: Strategy is still WAITING (no positions yet)
    if (strategy.status === "WAITING") {
        addStrategyLog(strategyId, "MANUAL ABORT triggered. Strategy was WAITING — no positions to close.", "INFO");
        strategy.status = "COMPLETED";
        if (strategy.interval) clearInterval(strategy.interval);
        updateStrategyInMemory(strategyId, {
            status: "COMPLETED",
            exit_type: "MANUAL_ABORT",
            legs: strategy.legs
        });
        activeStrategies.delete(strategyId);
        return true;
    }

    // CASE B: Strategy is IN_POSITION
    addStrategyLog(strategyId, "MANUAL SQUARE OFF triggered. Closing all positions...", "CRITICAL");

    const { config } = strategy;

    const isVirtual = config.is_virtual === true || strategy.is_virtual === true;

    if (!config.is_paper_trading && !isVirtual) {
        // We NO LONGER cancel slOrderId here. placeExitOrder will convert it to an Exit order.
    }

    try {
        const exitResults = await Promise.allSettled(strategy.legs.map(async (leg) => {
            if (leg.exited) return leg.exitOrderId;
            return await placeExitOrder({ config, leg, instrument: leg.instrument, exitType: "MANUAL_SQUARE_OFF" });
        }));

        const chaseErrors = exitResults.filter(r => r.status === 'rejected' && r.reason?.message?.startsWith("EXIT_CHASE_EXHAUSTED"));
        if (chaseErrors.length > 0) {
            strategy.exitAttempted = false; // Allow re-attempt if user resumes
            pauseStrategy(strategyId, `Manual Square Off chase failed: ${chaseErrors[0].reason.message}`);
        } else {
            const otherErrors = exitResults.filter(r => r.status === 'rejected');
            if (otherErrors.length > 0) {
                strategy.exitAttempted = false;
                pauseStrategy(strategyId, `Manual Square Off failed: ${otherErrors[0].reason.message}`);
                return true;
            }

            const exitOrders = exitResults.map(r => r.value);

            await checkAndCleanPendingOrdersBeforeExit(strategyId, strategy);

            strategy.status = "EXITED";
            updateStrategyInMemory(strategyId, {
                status: "EXITED",
                exit_type: "MANUAL_SQUARE_OFF",
                final_pnl_percent: strategy.pnlPercent || 0,
                totalPnlRupees: strategy.totalPnlRupees || 0,
                totalOriginalValue: strategy.totalOriginalValue || 0,
                legs: strategy.legs
            });

            if (strategy.interval) clearInterval(strategy.interval);
        }
    } catch (exitErr) {
        throw exitErr;
    }
    return true;
}

async function squareOffLeg(strategyId, legIndex, userId) {
    const { activeStrategies, addStrategyLog } = require("./strategy.state");
    const { placeExitOrder } = require("./strategy.execution");

    const strategy = activeStrategies.get(strategyId);
    if (!strategy) throw new Error("Strategy not found");
    if (userId && strategy.user_id !== userId) throw new Error("Unauthorized access to this strategy");
    const leg = strategy.legs[legIndex];
    if (!leg) throw new Error("Leg not found");
    if (leg.exited) return true;

    addStrategyLog(strategyId, `Manual Square Off for leg ${leg.instrument?.symbol || legIndex}`, "INFO");
    await placeExitOrder({ config: strategy.config, leg, instrument: leg.instrument, exitType: "MANUAL_LEG_SQUARE_OFF" });
    leg.exited = true;
    leg.exitType = "MANUAL_LEG_SQUARE_OFF";
    return true;
}

async function resumeStrategy(strategyId, userId) {
    const { activeStrategies, addStrategyLog, updateStrategyInMemory } = require("./strategy.state");
    const { executeStrategy } = require("./strategy.engine");
    const marketSocketService = require("../marketSocket.service");

    const strategy = activeStrategies.get(strategyId);
    if (!strategy) throw new Error("Strategy is not active or not found");
    if (userId && strategy.user_id !== userId) throw new Error("Unauthorized access to this strategy");
    if (strategy.status !== "PAUSED") throw new Error("Strategy is not in PAUSED state");

    // Reset markers
    strategy.error = null;
    strategy.exitAttempted = false;

    if (!strategy.legs || strategy.legs.length === 0) {
        // Paused during initial entry
        strategy.status = "WAITING";
        strategy.entryAttempted = false;
        addStrategyLog(strategyId, `Strategy RESUMED. Resetting entry attempt to retry...`, "INFO");
    } else {
        // Paused while in position
        strategy.status = "IN_POSITION";
        addStrategyLog(strategyId, `Strategy RESUMED from PAUSED state. Monitoring restarted.`, "INFO");
    }

    marketSocketService.sendAlertToUser(strategy.user_id, `Strategy resumed — monitoring active`, "success", strategyId);
    updateStrategyInMemory(strategyId, {
        status: strategy.status,
        error: null,
        entryAttempted: strategy.entryAttempted
    });

    // Re-start the engine interval
    executeStrategy(strategyId);

    return true;
}

async function switchVirtualMode(strategyId, targetVirtual, userId) {
    const { activeStrategies, addStrategyLog, updateStrategyInMemory, getLtpWithRetry } = require("./strategy.state");
    const { placeExitOrder, placeOrder, chaseOrderFill, placeStopLossWithRetry, cancelOrder } = require("./strategy.execution");
    const { roundToTick, getLimitOffsetAmt } = require("./strategy.offset");
    const marketSocketService = require("../marketSocket.service");

    const strategy = activeStrategies.get(strategyId);
    if (!strategy) throw new Error("Strategy not found or inactive");
    if (userId && strategy.user_id !== userId) throw new Error("Unauthorized access to this strategy");
    if (!["IN_POSITION", "WAITING"].includes(strategy.status)) {
        throw new Error(`Strategy must be IN_POSITION or WAITING to switch virtual mode. Current status: ${strategy.status}`);
    }

    const { config } = strategy;
    const isCurrentlyVirtual = strategy.is_virtual === true;

    if (targetVirtual === isCurrentlyVirtual) {
        return true; // Already in target mode
    }

    const exitTime = getISTExchangeFormat();
    const originalStatus = strategy.status;

    if (targetVirtual) {
        // --- SWITCHING TO VIRTUAL MODE ---
        addStrategyLog(strategyId, `Switching strategy to VIRTUAL mode. Closing open positions...`, "INFO");

        // Temporarily suspend monitoring to prevent race conditions during state transition
        strategy.status = "TRANSITIONING";
        updateStrategyInMemory(strategyId, { status: "TRANSITIONING" });

        const currentLegs = [...(strategy.legs || [])];
        const virtualLegsToPush = [];

        for (const leg of currentLegs) {
            if (!leg.exited) {
                // 1. If strategy is Live, cancel ANY exchange orders
                if (!config.is_paper_trading) {
                    if (leg.slOrderId) {
                        try {
                            await cancelOrder(config, "STOPLOSS", leg.slOrderId);
                            leg.slOrderId = null;
                        } catch (e) {
                            console.warn(`[SwitchVirtual] Failed to cancel SL order ${leg.slOrderId}: ${e.message}`);
                        }
                    }
                    if (!leg.entryPrice && leg.orderId) {
                        try {
                            try {
                                await cancelOrder(config, "NORMAL", leg.orderId);
                            } catch (e) {
                                await cancelOrder(config, "STOPLOSS", leg.orderId);
                            }
                            leg.orderId = null;
                        } catch (e) {
                            console.warn(`[SwitchVirtual] Failed to cancel entry order ${leg.orderId}: ${e.message}`);
                        }
                    }
                }

                const originalLeg = { ...leg };

                if (leg.entryPrice) {
                    // Broker fill time of the live exit order (null for paper / failed exits)
                    let liveExitTime = null;
                    if (!config.is_paper_trading) {
                        try {
                            await placeExitOrder({ config, leg, instrument: leg.instrument, exitType: "SWITCHED_TO_VIRTUAL" });
                            if (leg.exited) liveExitTime = leg.exitTime;
                        } catch (e) {
                            console.error(`[SwitchVirtual] Error exiting live leg ${leg.instrument?.symbol}: ${e.message}`);
                        }
                    }
                    const legExitTime = liveExitTime || exitTime;

                    // 2. Book PnL for the current active leg up to currentLtp
                    const exitLtp = leg.currentLtp || leg.entryPrice;
                    const pnlPoints = leg.leg.side === "BUY" ? (exitLtp - leg.entryPrice) : (leg.entryPrice - exitLtp);
                    const multiplier = parseFloat(config.quantity_multiplier) || 1;
                    const quantity = leg.leg.lots * parseInt(leg.instrument?.lotsize || 1) * multiplier;
                    const activePnlRupees = pnlPoints * quantity;

                    leg.state = "COMPLETED";
                    leg.exited = true;
                    leg.exitType = "SWITCHED_TO_VIRTUAL";
                    leg.exitTime = legExitTime;
                    leg.exitSnapshot = {
                        slTriggerPrice: leg.slTriggerPrice,
                        initialSlTriggerPrice: leg.initialSlTriggerPrice,
                        exitLtp: exitLtp,
                        exitTime: legExitTime,
                        peakPrice: leg.peakPrice || leg.max_peak_price
                    };
                    leg.bookedPnlPoints = (leg.bookedPnlPoints || 0) + pnlPoints;
                    leg.bookedPnlRupees = (leg.bookedPnlRupees || 0) + activePnlRupees;
                    leg.currentActivePnlPoints = 0;
                    leg.currentActivePnlRupees = 0;
                    leg.pnlPoints = leg.bookedPnlPoints;
                    leg.pnlRupees = leg.bookedPnlRupees;
                    if (leg.original_traded_price) {
                        leg.pnlPercent = (leg.pnlPoints / leg.original_traded_price) * 100;
                    }

                    // 3. Create a NEW Virtual Monitoring Leg to continue background monitoring
                    const virtualLeg = {
                        ...originalLeg,
                        leg: { ...originalLeg.leg },
                        instrument: originalLeg.instrument ? { ...originalLeg.instrument } : null,
                        orderId: `VIRTUAL-${Date.now()}-${originalLeg.legIndex}`,
                        uniqueOrderId: `VIRTUAL-${Date.now()}-${originalLeg.legIndex}`,
                        state: "VIRTUAL_MONITORING",
                        is_virtual_monitoring: true,
                        is_virtual_leg: true,
                        exited: false,
                        exitType: null,
                        isExiting: false,
                        entryTime: originalLeg.entryTime || exitTime,
                        entryPrice: originalLeg.entryPrice, // Continuous entry price for "what-if" PnL
                        currentLtp: exitLtp,
                        last_tick_price: exitLtp,
                        slOrderId: null,
                        slUniqueOrderId: null,
                        exitOrderId: null,
                        bookedPnlPoints: 0,
                        bookedPnlRupees: 0,
                        currentActivePnlPoints: 0,
                        currentActivePnlRupees: 0,
                        pnlPercent: 0,
                        pnlPoints: 0,
                        pnlRupees: 0
                    };

                    virtualLegsToPush.push(virtualLeg);
                } else {
                    const oldState = originalLeg.state;
                    
                    leg.state = "COMPLETED";
                    leg.exited = true;
                    leg.exitType = "SWITCHED_TO_VIRTUAL";
                    leg.exitTime = exitTime;

                    const virtualLeg = {
                        ...originalLeg,
                        leg: { ...originalLeg.leg },
                        instrument: originalLeg.instrument ? { ...originalLeg.instrument } : null,
                        orderId: `VIRTUAL-${Date.now()}-${originalLeg.legIndex}`,
                        uniqueOrderId: `VIRTUAL-${Date.now()}-${originalLeg.legIndex}`,
                        // If it was waiting for a limit fill (ACTIVE), just assume it enters virtually at LTP now to prevent stalling.
                        // Otherwise, preserve the waiting state.
                        state: oldState === "ACTIVE" ? "VIRTUAL_MONITORING" : oldState,
                        is_virtual_monitoring: true,
                        is_virtual_leg: true,
                        exited: false,
                        exitType: null,
                        isExiting: false,
                        entryTime: oldState === "ACTIVE" ? exitTime : originalLeg.entryTime,
                        entryPrice: oldState === "ACTIVE" ? originalLeg.currentLtp : originalLeg.entryPrice,
                        slOrderId: null,
                        slUniqueOrderId: null,
                        exitOrderId: null,
                        bookedPnlPoints: 0,
                        bookedPnlRupees: 0,
                        currentActivePnlPoints: 0,
                        currentActivePnlRupees: 0,
                        pnlPercent: 0,
                        pnlPoints: 0,
                        pnlRupees: 0,
                        // If the old leg had an active fill watcher (WAITING_FOR_FILL), the async
                        // watcher holds a ref to the old (now dead) leg object. Flag the new leg
                        // so the monitor loop re-places the order and spawns a fresh watcher.
                        needsOrderReplacement: oldState === "WAITING_FOR_FILL"
                    };
                    
                    virtualLegsToPush.push(virtualLeg);
                }
            }
        }

        strategy.legs = [...currentLegs, ...virtualLegsToPush];
        strategy.is_virtual = true;
        // Set config AFTER broker exits have already been placed
        strategy.config.is_virtual = true;
        strategy.status = originalStatus;

        updateStrategyInMemory(strategyId, {
            status: originalStatus,
            is_virtual: true,
            legs: strategy.legs
        });

        addStrategyLog(strategyId, `Strategy switched to VIRTUAL mode. Open positions closed and moved to Closed Legs. Virtual monitoring legs spawned.`, "INFO");
        marketSocketService.sendAlertToUser(strategy.user_id, `Strategy switched to VIRTUAL mode — active positions closed, virtual monitoring running`, "info", strategyId);
        return true;
    } else {
        // --- SWITCHING BACK FROM VIRTUAL MODE ---
        // Clear the virtual flag immediately so real broker orders are placed below
        strategy.status = "TRANSITIONING";
        strategy.is_virtual = false;
        strategy.config.is_virtual = false;
        addStrategyLog(strategyId, `Switching strategy back from VIRTUAL mode. Re-entering active legs...`, "INFO");
        updateStrategyInMemory(strategyId, { status: "TRANSITIONING", is_virtual: false });

        const currentLegs = [...(strategy.legs || [])];
        const newActiveLegsToPush = [];

        for (const leg of currentLegs) {
            if (!leg.exited) {
                const instrument = leg.instrument;
                if (!instrument) continue;

                // 1. Fetch fresh market LTP at the moment of switching back
                const currentLtp = await getLtpWithRetry({
                    exchange: instrument.exch_seg,
                    symboltoken: instrument.token,
                    connectionId: config.connectionId,
                    currentLtp: leg.currentLtp || 0
                });

                const originalLeg = { ...leg };

                if (leg.entryPrice) {
                    const reEntryPrice = (currentLtp && currentLtp > 0) ? currentLtp : (leg.currentLtp || leg.entryPrice);

                    // 2. Mark the virtual monitoring leg as EXITED with the fresh market price
                    leg.exited = true;
                    leg.state = "COMPLETED";
                    leg.exitType = config.is_paper_trading ? "SWITCHED_TO_PAPER" : "SWITCHED_TO_LIVE";
                    leg.exitTime = exitTime;
                    leg.currentLtp = reEntryPrice;

                    const pnlPts = leg.leg.side === "BUY" ? (reEntryPrice - leg.entryPrice) : (leg.entryPrice - reEntryPrice);
                    const multiplier = parseFloat(config.quantity_multiplier) || 1;
                    const qty = leg.leg.lots * parseInt(leg.instrument?.lotsize || 1) * multiplier;
                    leg.bookedPnlPoints = pnlPts;
                    leg.bookedPnlRupees = pnlPts * qty;
                    leg.pnlPoints = pnlPts;
                    leg.pnlRupees = leg.bookedPnlRupees;
                    if (leg.original_traded_price) {
                        leg.pnlPercent = (pnlPts / leg.original_traded_price) * 100;
                    }

                    leg.exitSnapshot = {
                        slTriggerPrice: leg.slTriggerPrice,
                        initialSlTriggerPrice: leg.initialSlTriggerPrice,
                        exitLtp: reEntryPrice,
                        exitTime: exitTime,
                        peakPrice: leg.peakPrice || leg.max_peak_price
                    };
                    const isReentered = (leg.reentry_count || 0) > 0;
                    const isSlOverride = isReentered && leg.leg.reentry_sl_enabled === true;
                    const isSlEnabled = isSlOverride ? true : leg.leg.sl_enabled !== false;
                    const activeSlType = isSlOverride
                        ? (leg.leg.reentry_sl_type || "PERCENTAGE")
                        : (leg.leg.sl_type || "PERCENTAGE");
                    const baseSlValue = isSlOverride
                        ? leg.leg.reentry_sl_value
                        : (leg.leg.sl_value || leg.leg.stop_loss);

                    const existingSlTrigger = isSlEnabled ? (leg.slTriggerPrice || leg.initialSlTriggerPrice) : null;
                    let liveOrderId = null;
                    let liveUniqueOrderId = null;
                    let executionEntryPrice = reEntryPrice;
                    let slOrderId = null;
                    let slUniqueOrderId = null;
                    let slTriggerPrice = existingSlTrigger;
                    let slLimitPrice = null;
                    let liveEntryTime = null; // Broker fill time of the live entry order

                    if (!config.is_paper_trading) {
                        // LIVE strategy: place real entry order on broker
                        try {
                            const entrySide = leg.leg.side;
                            const offsetAmt = getLimitOffsetAmt(reEntryPrice, config);
                            const finalPrice = entrySide === "BUY"
                                ? roundToTick(reEntryPrice + offsetAmt).toString()
                                : roundToTick(reEntryPrice - offsetAmt).toString();

                            const entryConfig = {
                                ...config,
                                side: entrySide,
                                variety: "NORMAL",
                                ordertype: "LIMIT",
                                price: finalPrice,
                                lots: leg.leg.lots
                            };

                            const orderData = await placeOrder(entryConfig, instrument, config.connectionId);
                            liveOrderId = orderData.orderid;
                            liveUniqueOrderId = orderData.uniqueorderid;

                            const fillMeta = {};
                            const fillPrice = await chaseOrderFill({
                                orderId: orderData.orderid,
                                uniqueOrderId: orderData.uniqueorderid,
                                instrument,
                                config,
                                legSide: entrySide,
                                lots: leg.leg.lots,
                                connectionId: config.connectionId,
                                strategyId,
                                baseLtp: reEntryPrice,
                                forceLive: true,  // strategy.is_virtual is still true in-memory during this transition
                                fillMeta
                            });

                            if (fillPrice) {
                                executionEntryPrice = fillPrice;
                                liveEntryTime = fillMeta.time || null;
                                addStrategyLog(strategyId, `Re-entered LIVE leg ${instrument.symbol} at ₹${fillPrice}`, "INFO");

                                if (config.variety === "STOPLOSS" && isSlEnabled && (Number(baseSlValue) > 0 || Number(existingSlTrigger) > 0)) {
                                    try {
                                        let slValueToUse = baseSlValue;
                                        if (Number(slValueToUse) > 0) {
                                            if (isReentered && leg.leg.reentry_sl_multiplier_entry_candle && leg.leg.reentry_sl_multiplier_value) {
                                                slValueToUse = slValueToUse * parseFloat(leg.leg.reentry_sl_multiplier_value);
                                                leg.sl_multiplier_applied = true;
                                            } else if (!isReentered && leg.leg.sl_multiplier_entry_candle && leg.leg.sl_multiplier_value) {
                                                slValueToUse = slValueToUse * parseFloat(leg.leg.sl_multiplier_value);
                                                leg.sl_multiplier_applied = true;
                                            }
                                        }

                                        const slOrder = await placeStopLossWithRetry({
                                            baseConfig: config,
                                            legSide: entrySide,
                                            entryPrice: fillPrice,
                                            instrument,
                                            lots: leg.leg.lots,
                                            slType: activeSlType,
                                            slValue: slValueToUse,
                                            slLimitMargin: leg.leg.sl_limit_margin !== undefined && leg.leg.sl_limit_margin !== null && leg.leg.sl_limit_margin !== ''
                                                ? leg.leg.sl_limit_margin
                                                : (config.entry_limit_offset || 0),
                                            slLimitMarginType: leg.leg.sl_limit_margin_type || config.entry_limit_offset_type || "POINTS",
                                            connectionId: config.connectionId,
                                            strategyId,
                                            overrideSlTriggerPrice: existingSlTrigger
                                        });
                                        if (slOrder?.orderid) {
                                            slOrderId = slOrder.orderid;
                                            slUniqueOrderId = slOrder.uniqueorderid;
                                            slLimitPrice = slOrder.price;
                                            slTriggerPrice = slOrder.triggerprice;
                                        }
                                    } catch (slErr) {
                                        console.error(`[SwitchVirtual] Failed to re-place SL for ${instrument.symbol}: ${slErr.message}`);
                                    }
                                }
                            }
                        } catch (err) {
                            console.error(`[SwitchVirtual] Live re-entry failed for ${instrument.symbol}: ${err.message}`);
                            addStrategyLog(strategyId, `Live re-entry FAILED for ${instrument.symbol}: ${err.message}`, "ERROR");
                        }
                    } else {
                        addStrategyLog(strategyId, `Re-entered PAPER leg ${instrument.symbol} at ₹${reEntryPrice}`, "INFO");
                    }

                    // 3. Create a NEW Active Running Leg preserving virtual SL trigger prices
                    const newRunningLeg = {
                        ...originalLeg,
                        leg: { ...originalLeg.leg },
                        instrument: { ...instrument },
                        orderId: liveOrderId || `PAPER-${Date.now()}-${originalLeg.legIndex}`,
                        uniqueOrderId: liveUniqueOrderId || `UPAPER-${Date.now()}-${originalLeg.legIndex}`,
                        state: "ACTIVE",
                        is_virtual_monitoring: false,
                        is_virtual_leg: false,
                        exited: false,
                        exitType: null,
                        isExiting: false,
                        entryPrice: executionEntryPrice,
                        currentLtp: reEntryPrice,
                        last_tick_price: reEntryPrice,
                        entryTime: liveEntryTime || getISTExchangeFormat(),
                        slOrderId: slOrderId,
                        slUniqueOrderId: slUniqueOrderId,
                        exitOrderId: null,
                        slTriggerPrice: isSlEnabled ? (slTriggerPrice || existingSlTrigger) : null,
                        initialSlTriggerPrice: isSlEnabled ? (originalLeg.initialSlTriggerPrice || existingSlTrigger || slTriggerPrice) : null,
                        slLimitPrice: slLimitPrice,
                        peakPrice: Math.max(executionEntryPrice, originalLeg.peakPrice || 0),
                        max_peak_price: Math.max(executionEntryPrice, originalLeg.max_peak_price || 0),
                        max_low_price: originalLeg.max_low_price ? Math.min(executionEntryPrice, originalLeg.max_low_price) : executionEntryPrice,
                        original_traded_price: executionEntryPrice,
                        base_otp: executionEntryPrice,
                        bookedPnlPoints: 0,
                        bookedPnlRupees: 0,
                        currentActivePnlPoints: 0,
                        currentActivePnlRupees: 0,
                        pnlPercent: 0,
                        pnlPoints: 0,
                        pnlRupees: 0
                    };

                    newActiveLegsToPush.push(newRunningLeg);
                } else {
                    const oldState = originalLeg.state;

                    leg.exited = true;
                    leg.state = "COMPLETED";
                    leg.exitType = config.is_paper_trading ? "SWITCHED_TO_PAPER" : "SWITCHED_TO_LIVE";
                    leg.exitTime = exitTime;

                    const newRunningLeg = {
                        ...originalLeg,
                        leg: { ...originalLeg.leg },
                        instrument: { ...instrument },
                        orderId: null,
                        uniqueOrderId: null,
                        state: oldState === "VIRTUAL_MONITORING" ? "ACTIVE" : oldState,
                        is_virtual_monitoring: false,
                        is_virtual_leg: false,
                        exited: false,
                        exitType: null,
                        isExiting: false,
                        slOrderId: null,
                        slUniqueOrderId: null,
                        exitOrderId: null,
                        bookedPnlPoints: 0,
                        bookedPnlRupees: 0,
                        currentActivePnlPoints: 0,
                        currentActivePnlRupees: 0,
                        pnlPercent: 0,
                        pnlPoints: 0,
                        pnlRupees: 0,
                        // Flag orphaned WAITING_FOR_FILL legs for order re-placement by monitor loop
                        needsOrderReplacement: oldState === "WAITING_FOR_FILL"
                    };
                    
                    newActiveLegsToPush.push(newRunningLeg);
                }
            }
        }

        strategy.legs = [...currentLegs, ...newActiveLegsToPush];
        strategy.is_virtual = false;
        strategy.config.is_virtual = false;
        strategy.status = originalStatus;

        updateStrategyInMemory(strategyId, {
            status: originalStatus,
            is_virtual: false,
            legs: strategy.legs
        });

        addStrategyLog(strategyId, `Strategy switched back from VIRTUAL mode. Re-entered active legs.`, "INFO");
        marketSocketService.sendAlertToUser(strategy.user_id, `Strategy switched back to active mode`, "success", strategyId);
        return true;
    }
}

module.exports = {
    handleLegStopOut,
    pauseStrategy,
    stopStrategy,
    squareOffAndStopOnMarginError,
    squareOffStrategy,
    squareOffLeg,
    resumeStrategy,
    switchVirtualMode,
    checkAndCleanPendingOrdersBeforeExit
};



function roundToTick(price, tick = 0.05) {
    if (price === null || price === undefined || isNaN(price)) return 0;
    return Number(Math.max(tick, Math.round(price / tick) * tick).toFixed(2));
}

function getLimitOffsetAmt(basePrice, config) {
    const val = parseFloat(config.entry_limit_offset || 0);
    if (!basePrice || val <= 0) return val;
    if (config.entry_limit_offset_type === 'PERCENTAGE') {
        return basePrice * (val / 100);
    }
    return val;
}

function computeStopLossExitPrices(entryPrice, side, slType, slValue, limitMargin, marginType = 'POINTS') {
    const val = Number(slValue || 0);
    const rawMargin = Number(limitMargin || 0);
    if (!entryPrice || val <= 0) return null;

    let trigger;
    if (slType === "POINTS") {
        trigger = side === "BUY"
            ? entryPrice - val
            : entryPrice + val;
    } else {
        // Default to PERCENTAGE
        trigger = side === "BUY"
            ? entryPrice * (1 - val / 100)
            : entryPrice * (1 + val / 100);
    }

    const margin = marginType === 'PERCENTAGE' ? (trigger * (rawMargin / 100)) : rawMargin;

    const limit = side === "BUY"
        ? trigger - margin
        : trigger + margin;

    return {
        trigger: roundToTick(trigger),
        limit: roundToTick(limit)
    };
}

function computeTargetTriggerPrice(entryPrice, side, targetType, targetValue) {
    const val = Number(targetValue || 0);
    if (!entryPrice || val <= 0) return null;

    const trigger = targetType === "POINTS"
        ? (side === "BUY" ? entryPrice + val : entryPrice - val)
        : (side === "BUY" ? entryPrice * (1 + val / 100) : entryPrice * (1 - val / 100));

    return roundToTick(trigger);
}

function computeRelativeTriggerPrice(basePrice, mode = "", value = 0) {
    const val = parseFloat(value || 0);
    let price = basePrice;
    if (mode.includes("PLUS_PCT") || mode === "PERCENTAGE") price = basePrice + (basePrice * val / 100);
    else if (mode.includes("PLUS_PTS") || mode === "POINTS") price = basePrice + val;
    else if (mode.includes("MINUS_PCT")) price = basePrice - (basePrice * val / 100);
    else if (mode.includes("MINUS_PTS")) price = basePrice - val;
    return roundToTick(price);
}

function resolveLegTargetParams(leg, config = null) {
    const legCfg = leg?.leg || {};
    const isReentered = (leg?.reentry_count || 0) > 0;
    const isTargetOverride = isReentered && legCfg.reentry_target_enabled === true;

    return {
        isReentered,
        isTargetOverride,
        isTargetEnabled: isTargetOverride ? true : legCfg.target_enabled === true,
        activeTargetType: isTargetOverride ? (legCfg.reentry_target_type || "PERCENTAGE") : (legCfg.target_type || "PERCENTAGE"),
        activeTargetValue: isTargetOverride ? legCfg.reentry_target_value : legCfg.target_value,
        isMultiplierEntryCandle: isTargetOverride ? !!legCfg.reentry_target_multiplier_entry_candle : !!legCfg.target_multiplier_entry_candle,
        multiplierValue: isTargetOverride ? legCfg.reentry_target_multiplier_value : legCfg.target_multiplier_value,
        isTargetCandleOpen: !isReentered && !!(
            leg?.is_target_price_on_candle_open ||
            leg?.target_price_on_candle_open ||
            leg?.target_based_on_candle_open ||
            legCfg.is_target_price_on_candle_open ||
            legCfg.target_price_on_candle_open ||
            legCfg.target_based_on_candle_open ||
            config?.is_target_price_on_candle_open ||
            config?.target_price_on_candle_open ||
            config?.target_based_on_candle_open
        )
    };
}

function getReentryConfigForTrigger(legConfig, triggerSource = "SL") {
    if (!legConfig) return {};
    if (triggerSource === "TARGET") {
        if (legConfig.target_reentry && typeof legConfig.target_reentry === "object") {
            return legConfig.target_reentry;
        }
        if (legConfig.reentry_type === "REENTRY_ON_TARGET") {
            return legConfig;
        }
        return {};
    }
    if (legConfig.reentry_type === "REENTRY_ON_TARGET" && !legConfig.target_reentry) {
        return {};
    }
    return legConfig;
}

function getActiveReentryConfig(leg) {
    return getReentryConfigForTrigger(leg?.leg, leg?.reentryTrigger || "SL");
}

function incrementLegReentryCount(leg) {
    if (!leg) return;
    if (leg.reentryTrigger === "TARGET") {
        leg.target_reentry_count = (leg.target_reentry_count || 0) + 1;
    } else {
        leg.sl_reentry_count = (leg.sl_reentry_count ?? leg.reentry_count ?? 0) + 1;
    }
    leg.reentry_count = (leg.sl_reentry_count || 0) + (leg.target_reentry_count || 0);
}

function resolveUniversalOrderParams({ targetPrice, currentLtp, side, offset }) {
    let variety = "NORMAL";
    let ordertype = "LIMIT";
    let price = targetPrice;
    let triggerprice = "0";

    const roundedTarget = roundToTick(targetPrice);
    const roundedLtp = roundToTick(currentLtp);

    if (side === "SELL") {
        if (roundedTarget < roundedLtp) {
            // Sell BELOW current LTP -> Stop Loss Limit (Breakout Down)
            variety = "STOPLOSS";
            ordertype = "STOPLOSS_LIMIT";
            triggerprice = roundedTarget.toString();
            price = roundToTick(roundedTarget - offset).toString();
        } else {
            // Sell ABOVE current LTP -> Regular Limit (Retracement Up)
            variety = "NORMAL";
            ordertype = "LIMIT";
            price = roundToTick(roundedTarget - offset).toString();
        }
    } else {
        // side === "BUY"
        if (roundedTarget > roundedLtp) {
            // Buy ABOVE current LTP -> Stop Loss Limit (Breakout Up)
            variety = "STOPLOSS";
            ordertype = "STOPLOSS_LIMIT";
            triggerprice = roundedTarget.toString();
            price = roundToTick(roundedTarget + offset).toString();
        } else {
            // Buy BELOW current LTP -> Regular Limit (Retracement Down)
            variety = "NORMAL";
            ordertype = "LIMIT";
            price = roundToTick(roundedTarget + offset).toString();
        }
    }

    return { variety, ordertype, price, triggerprice };
}

module.exports = {
    roundToTick,
    getLimitOffsetAmt,
    computeStopLossExitPrices,
    computeTargetTriggerPrice,
    computeRelativeTriggerPrice,
    resolveLegTargetParams,
    getReentryConfigForTrigger,
    getActiveReentryConfig,
    incrementLegReentryCount,
    resolveUniversalOrderParams
};

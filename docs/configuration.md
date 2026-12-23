# Configuration Guide

## Environment Variables

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `LICENSE_KEY` | ✅ | - | License key from jlp.finance |
| `CLOUD_API_URL` | ❌ | `https://jlp.finance` | SaaS platform URL (license, data sync) |
| `HEDGE_API_URL` | ❌ | `https://api.jlp.finance` | Hedge calculation API |
| `CLOUD_ENABLED` | ❌ | `true` | Enable cloud features |
| `REPORT_INTERVAL` | ❌ | `300` | Data reporting interval (seconds) |
| `LOG_LEVEL` | ❌ | `INFO` | Log level |
| `TZ` | ❌ | `Asia/Shanghai` | Timezone |

## accounts.json Structure

```json
{
  "accounts": [
    {
      "name": "Main Account",
      "enabled": true,
      "asterdex": {
        "chain": "evm",
        "user_address": "YOUR_MAIN_WALLET_ADDRESS",
        "signer_address": "0xYOUR_API_WALLET_ADDRESS",
        "private_key": "YOUR_API_WALLET_PRIVATE_KEY"
      },
      "trading": {
        "leverage": 1,
        "slippage": 0.001,
        "maker_order": {
          "enabled": true,
          "order_timeout": 5.0,
          "split_order_enabled": true,
          "split_order_threshold": 1500.0
        }
      }
    }
  ],
  "global": {
    "hedge_api_url": "https://api.jlp.finance",
    "rebalance_interval": 600,
    "rebalance_threshold": 0.02
  },
  "cloud": {
    "enabled": true,
    "api_url": "https://jlp.finance",
    "license_key": "YOUR_LICENSE_KEY"
  }
}
```

## Trading Parameters

| Parameter | Description | Default |
|-----------|-------------|---------|
| `rebalance_interval` | Rebalance check interval (seconds) | 600 |
| `rebalance_threshold` | Position deviation threshold to trigger rebalance | 0.02 (2%) |
| `max_funding_rate` | Maximum acceptable funding rate | 0.001 (0.1%) |
| `min_margin_ratio` | Minimum margin ratio warning | 0.1 (10%) |

## Maker Order Settings

| Parameter | Description | Default |
|-----------|-------------|---------|
| `enabled` | Enable maker (limit) orders | true |
| `order_timeout` | How long an order may sit behind the best price before it is re-placed (seconds). An order at the best price keeps its queue position | 5.0 |
| `split_order_enabled` | Split large orders | true |
| `split_order_threshold` | Split threshold (USD) | 1500.0 |
| `split_order_min_value` / `split_order_max_value` | Size range of each split order (USD) | 300.0 / 800.0 |

## Platform Settings

The executor fetches your strategy settings from the platform every 5 minutes (`cloud.sync_interval` in `accounts.json`). A setting you changed on the platform overrides `accounts.json` and `.env` for every account under the license, from the next rebalance check. A rebalance that is already running is never interrupted.

| Platform setting | Local setting | System default | Accepted range |
|------------------|---------------|----------------|----------------|
| `rebalanceThreshold` | `global.rebalance_threshold` | 0.02 | 0.001 - 0.5 |
| `rebalanceInterval` | `global.rebalance_interval` | 300 | 60 - 3600 seconds |
| `leverage` | `trading.leverage` | 1 | 1 - 10 |
| `useMakerOrder` | `maker_order.enabled` | true | |
| `orderTimeout` | `maker_order.order_timeout` | 60 | 10 - 300 seconds |
| `splitOrderEnabled` | `maker_order.split_order_enabled` | true | |
| `splitOrderThreshold` | `maker_order.split_order_threshold` | 1500 | 10 - 1000000 USD |
| `splitOrderMinValue` / `splitOrderMaxValue` | `maker_order.split_order_min_value` / `_max_value` | 300 / 800 | 10 - 1000000 USD, min <= max |
| `minOrderSizeSol` / `Eth` / `Btc` | `trading.min_order_size` | 8.0 (older accounts 1.0) / 0.1 / 0.01 | up to 10000 / 1000 / 100 |

- **A value equal to the system default counts as "not set"**, and the local value stays in effect. The platform returns its defaults for everyone, and they differ from what `install.sh` writes (for example 300 vs 600 seconds), so applying them blindly would make untouched accounts trade more often and pay more fees. To use a value that equals a system default, set it in `accounts.json`.
- Resetting a setting to the system default on the platform restores the local value.
- An invalid value is ignored on its own, with a warning in the log. If the platform is unreachable, the last applied settings stay in effect.
- The log line `采用平台策略参数: ...` lists what is currently overridden.

## Protection Against Bad Data

- The executor rejects a hedge target that is zero, missing a symbol, or inconsistent with the JLP value. It never closes shorts because of a zero target.
- If any symbol has to move by more than 20% of its current short (including the first open), the executor waits for three consistent readings, about two minutes, before it trades.
- If the JLP balance reads zero while shorts are open, the executor keeps the shorts and sends one alert.

## Notifications

All notifications (Telegram, WeChat) are managed through the SaaS dashboard.

Configure at: [jlp.finance/hedge/config](https://jlp.finance/hedge/config)

The local executor only handles trading - no notification code runs locally.

## Get Your Credentials

1. **License Key**: [jlp.finance/settings/license](https://jlp.finance/settings/license)
2. **AsterDex API**: [asterdex.com/api-management](https://www.asterdex.com/api-management)

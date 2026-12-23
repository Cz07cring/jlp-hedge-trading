# JLP Hedge Trading

**Delta-Neutral Hedging Executor for JLP Tokens**

[English](#english) | [中文](#中文)

---

<a name="english"></a>
## 🇺🇸 English

### Overview

JLP Hedge Trading is an automated delta-neutral hedging system for JLP (Jupiter Liquidity Pool) tokens. It hedges your JLP exposure by opening short positions on AsterDex, allowing you to earn JLP APR yield while minimizing directional risk.

### Features

- **Delta Neutral Hedging** - Automatically calculate and hedge SOL/ETH/BTC exposure from JLP holdings
- **Maker Order Execution** - Use GTX (Post-Only) limit orders to reduce trading fees
- **Large Order Splitting** - Automatically split large orders to minimize market impact
- **Cloud Sync** - Real-time data reporting, remote configuration, and alerts

### Quick Start

#### 📦 Option 1: Install Script (Recommended)

```bash
curl -fsSL https://jlp.finance/install.sh | sudo -E bash
```

For Ubuntu and Debian servers. The script installs Docker if it is missing, asks for your License Key and wallet settings, and starts the executor in `~/jlp-hedge`. The [deployment guide](https://jlp.finance/docs/deployment) explains each prompt.

#### 🐳 Option 2: Docker Compose

```bash
# 1. Create directories
mkdir -p ~/jlp-hedge/{data,logs}
cd ~/jlp-hedge

# 2. Download docker-compose.yml and the account template
curl -fsSL https://raw.githubusercontent.com/Cz07cring/jlp-hedge-trading/main/docker-compose.yml -o docker-compose.yml
curl -fsSL https://raw.githubusercontent.com/Cz07cring/jlp-hedge-trading/main/config/accounts.example.json -o data/accounts.json

# 3. Fill in your wallet settings
nano data/accounts.json

# 4. Create .env file
echo "LICENSE_KEY=JLP-XXXX-XXXX-XXXX-XXXX" > .env

# 5. Protect the files. The container runs as UID 1000
chmod 600 .env data/accounts.json
sudo chown -R 1000:1000 data logs

# 6. Start service
docker compose up -d

# View logs
docker compose logs -f
```

#### 🐍 Option 3: Python Manual Installation

```bash
git clone https://github.com/Cz07cring/jlp-hedge-trading.git
cd jlp-hedge-trading

python -m venv venv
source venv/bin/activate  # Windows: venv\Scripts\activate

pip install -r requirements.txt
cp config/accounts.example.json config/accounts.json
# Edit config/accounts.json

python main.py
```

### Upgrades and Logs

**Upgrade from the web page.** Run this once on the server:

```bash
curl -fsSL https://jlp.finance/enable-updates.sh | sudo -E bash
```

New versions then appear at [jlp.finance/settings/license](https://jlp.finance/settings/license). Nothing is upgraded until you approve it there. The upgrade waits for the current rebalance to finish. If the new version cannot read your positions, the previous version is restored. `.env` must contain `DOCKER_IMAGE` with a version tag, as `install.sh` writes it.

**Read logs on the web page (version 1.2.11 or later).** The executor uploads new log lines every 30 seconds to [jlp.finance/hedge/logs](https://jlp.finance/hedge/logs). They are kept for 7 days. Private keys, signatures and the License Key are removed before the upload. Wallet addresses and positions are included. Set `LOG_UPLOAD=false` in `.env` to keep logs on your server only.

### Environment Variables

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `LICENSE_KEY` | ✅ | - | License key from jlp.finance |
| `CLOUD_API_URL` | ❌ | `https://jlp.finance` | SaaS platform URL (for license, data sync) |
| `HEDGE_API_URL` | ❌ | `https://api.jlp.finance` | Hedge calculation API endpoint |
| `CLOUD_ENABLED` | ❌ | `true` | Enable cloud features |
| `REPORT_INTERVAL` | ❌ | `300` | Data reporting interval (seconds) |
| `LOG_UPLOAD` | ❌ | `true` | Upload run logs to the platform (version 1.2.11 or later) |
| `LOG_LEVEL` | ❌ | `INFO` | Log level (DEBUG/INFO/WARNING/ERROR) |
| `TZ` | ❌ | `Asia/Shanghai` | Timezone |
| `SPLIT_ORDER_ENABLED` | ❌ | `true` | Enable order splitting |
| `SPLIT_ORDER_THRESHOLD` | ❌ | `1500` | Split threshold in USD |
| `SPLIT_ORDER_MIN_VALUE` | ❌ | `300` | Minimum order value in USD |
| `SPLIT_ORDER_MAX_VALUE` | ❌ | `800` | Maximum order value in USD |
| `MIN_ORDER_SIZE_SOL` | ❌ | `8.0` | Minimum SOL hedge-leg order quantity (contracts) |
| `MIN_ORDER_SIZE_ETH` | ❌ | `0.1` | Minimum ETH order quantity |
| `MIN_ORDER_SIZE_BTC` | ❌ | `0.01` | Minimum BTC order quantity |

> Defaults above are what `install.sh` and the jlp.finance deploy page write. If neither an environment variable nor `accounts.json` sets a value, the code falls back to: split threshold/min/max `500` / `100` / `300` USD, minimum order size SOL `0.01` / ETH `0.001` / BTC `0.0001`.
> `HEDGE_API_URL` overrides `global.hedge_api_url` in `accounts.json` only when non-empty. Order quantities are rounded **down** to the symbol precision.

### Configuration

```json
{
  "accounts": [{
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
        "order_timeout": 5.0
      }
    }
  }],
  "cloud": {
    "enabled": true,
    "api_url": "https://jlp.finance",
    "license_key": "YOUR_LICENSE_KEY"
  }
}
```

AsterDex V3 signs every request with an EVM API wallet, so `chain` is always `"evm"`. `user_address` is the main wallet that deposited on AsterDex: an EVM address (`0x...`) or a Solana address, written exactly as AsterDex shows it (an account without a deposit gets `-5050`). `signer_address` / `private_key` are the API wallet used for EIP-712 signing and are EVM in both cases. Keep the private key only in `data/accounts.json` on your server (`chmod 600`). Accounts with `chain: "solana"` (the old V1 API key setup) are rejected at startup.

💡 **Tip**: The [License page](https://jlp.finance/settings/license) has a config generator that creates this file for you.

### Cloud Features

Connect to [JLP Hedge SaaS](https://jlp.finance) for:

| Feature | Description |
|---------|-------------|
| 📊 Real-time Dashboard | Monitor equity, profits, and positions online |
| 🔔 Notifications | Telegram / WeChat alerts |
| 📜 Run Logs | Read executor logs without logging in to the server |
| ⚙️ Remote Config | Strategy settings changed on the platform apply from the next rebalance check ([details](docs/configuration.md#platform-settings)) |
| 📈 Historical Data | Equity curves and rebalance history |
| 🔄 Multi-Account | Lifetime plan supports up to 100 accounts |

### Pricing

| Plan | Price | Accounts | Description |
|------|-------|----------|-------------|
| Pro (Monthly) | $29/mo | 1 | Individual users |
| Pro (Yearly) | $288/yr | 1 | Save money |
| Lifetime | $688 | 100 | Multi-account support |

### Security

- ✅ **Local Private Keys** - The API wallet private key is stored only on your server
- ✅ **Open Source** - Full code available for audit
- ✅ **Cloud Optional** - Can run completely offline
- ✅ **Non-root User** - Docker runs as non-root for security

### Links

- 🌐 **Website**: [jlp.finance](https://jlp.finance)
- 📊 **Dashboard**: [jlp.finance/dashboard](https://jlp.finance/dashboard)
- 📖 **Documentation**: [jlp.finance/docs](https://jlp.finance/docs)
- ⚙️ **License and Deployment**: [jlp.finance/settings/license](https://jlp.finance/settings/license)

---

<a name="中文"></a>
## 🇨🇳 中文

### 概述

JLP Hedge Trading 是一个 JLP (Jupiter Liquidity Pool) 代币的 Delta 中性对冲系统。通过在 AsterDex 做空对冲 JLP 的风险敞口，让您在降低方向性风险的同时赚取 JLP APR 收益。

### 功能特性

- **Delta 中性对冲** - 自动计算 JLP 持仓的 SOL/ETH/BTC 敞口，在 AsterDex 开空单对冲
- **Maker 订单执行** - 使用 GTX (Post-Only) 限价单，降低交易手续费
- **大单拆分** - 自动拆分大额订单，减少市场冲击
- **云端同步** - 实时数据上报、远程配置、通知告警

### 快速开始

#### 📦 方式一：一键安装脚本（推荐）

```bash
curl -fsSL https://jlp.finance/install.sh | sudo -E bash
```

适用于 Ubuntu 和 Debian 服务器。脚本会安装 Docker（如果没有），引导填写 License Key 和钱包配置，然后在 `~/jlp-hedge` 启动执行器。每一步的填写说明见[部署指南](https://jlp.finance/zh/docs/deployment)。

#### 🐳 方式二：Docker Compose 部署

```bash
# 1. 创建目录
mkdir -p ~/jlp-hedge/{data,logs}
cd ~/jlp-hedge

# 2. 下载 docker-compose.yml 和账户配置模板
curl -fsSL https://raw.githubusercontent.com/Cz07cring/jlp-hedge-trading/main/docker-compose.yml -o docker-compose.yml
curl -fsSL https://raw.githubusercontent.com/Cz07cring/jlp-hedge-trading/main/config/accounts.example.json -o data/accounts.json

# 3. 填写钱包配置
nano data/accounts.json

# 4. 创建 .env 文件
echo "LICENSE_KEY=JLP-XXXX-XXXX-XXXX-XXXX" > .env

# 5. 限制文件权限。容器以 UID 1000 运行
chmod 600 .env data/accounts.json
sudo chown -R 1000:1000 data logs

# 6. 启动服务
docker compose up -d

# 查看日志
docker compose logs -f
```

#### 🐍 方式三：Python 手动安装

```bash
git clone https://github.com/Cz07cring/jlp-hedge-trading.git
cd jlp-hedge-trading

python -m venv venv
source venv/bin/activate  # Windows: venv\Scripts\activate

pip install -r requirements.txt
cp config/accounts.example.json config/accounts.json
# 编辑 config/accounts.json

python main.py
```

### 升级和日志

**在网页上升级。** 先在服务器上运行一次：

```bash
curl -fsSL https://jlp.finance/enable-updates.sh | sudo -E bash
```

之后新版本会显示在 [jlp.finance/settings/license](https://jlp.finance/zh/settings/license)，你确认后才会升级。升级会等当前调仓结束。新版本读不到仓位时，自动退回旧版本。`.env` 里要有带版本号的 `DOCKER_IMAGE`，`install.sh` 会自动写入。

**在网页上看日志（1.2.11 起）。** 执行器每 30 秒把新日志上传到 [jlp.finance/hedge/logs](https://jlp.finance/zh/hedge/logs)，保留 7 天。上传前会去掉私钥、签名和 License Key，钱包地址和仓位会保留。在 `.env` 里设置 `LOG_UPLOAD=false`，日志就只留在你的服务器上。

### 环境变量

| 变量 | 必填 | 默认值 | 说明 |
|------|------|--------|------|
| `LICENSE_KEY` | ✅ | - | License Key（从 SaaS 获取） |
| `CLOUD_API_URL` | ❌ | `https://jlp.finance` | SaaS 平台地址（License 验证、数据同步） |
| `HEDGE_API_URL` | ❌ | `https://api.jlp.finance` | 对冲计算 API 地址 |
| `CLOUD_ENABLED` | ❌ | `true` | 启用云端功能 |
| `REPORT_INTERVAL` | ❌ | `300` | 数据上报间隔（秒） |
| `LOG_UPLOAD` | ❌ | `true` | 把运行日志上传到平台（1.2.11 起） |
| `LOG_LEVEL` | ❌ | `INFO` | 日志级别 |
| `TZ` | ❌ | `Asia/Shanghai` | 时区 |
| `SPLIT_ORDER_ENABLED` | ❌ | `true` | 是否启用拆单 |
| `SPLIT_ORDER_THRESHOLD` | ❌ | `1500` | 拆单阈值（USD） |
| `SPLIT_ORDER_MIN_VALUE` | ❌ | `300` | 单笔最小金额（USD） |
| `SPLIT_ORDER_MAX_VALUE` | ❌ | `800` | 单笔最大金额（USD） |
| `MIN_ORDER_SIZE_SOL` | ❌ | `8.0` | SOL 对冲腿最小下单数量（合约） |
| `MIN_ORDER_SIZE_ETH` | ❌ | `0.1` | ETH 最小下单数量 |
| `MIN_ORDER_SIZE_BTC` | ❌ | `0.01` | BTC 最小下单数量 |

> 上表默认值是 `install.sh` 和 jlp.finance 部署页写入的值。环境变量和 `accounts.json` 都没设置时，代码内置回退值为：拆单阈值/最小/最大 `500` / `100` / `300` USD，最小下单量 SOL `0.01` / ETH `0.001` / BTC `0.0001`。
> `HEDGE_API_URL` 非空时才覆盖 `accounts.json` 的 `global.hedge_api_url`。下单数量按精度**向下**取整。
> 可选的净值报告脚本 `scripts/run_reporter.py` 需额外安装 `pip install -r requirements-reporter.txt`，交易镜像不包含这些依赖。

### 配置说明

```json
{
  "accounts": [{
    "name": "主账户",
    "enabled": true,
    "asterdex": {
      "chain": "evm",
      "user_address": "你的主钱包地址",
      "signer_address": "0x你的 API 钱包地址",
      "private_key": "你的 API 钱包私钥"
    },
    "trading": {
      "leverage": 1,
      "slippage": 0.001,
      "maker_order": {
        "enabled": true,
        "order_timeout": 5.0
      }
    }
  }],
  "cloud": {
    "enabled": true,
    "api_url": "https://jlp.finance",
    "license_key": "你的 License Key"
  }
}
```

AsterDex V3 的每个请求都由 EVM API 钱包签名，所以 `chain` 固定写 `"evm"`。`user_address` 是在 AsterDex 入过金的主钱包，可以是 EVM 地址（`0x...`）或 Solana 地址，按 AsterDex 显示的原样填写（没有入金时 V3 返回 `-5050`）。`signer_address` / `private_key` 是用于 EIP-712 签名的 API 钱包，两种主钱包都用 EVM 格式。私钥只保存在服务器的 `data/accounts.json`（`chmod 600`）。`chain: "solana"`（旧的 V1 API Key 方式）启动时直接报错。

💡 **提示**：[授权页](https://jlp.finance/zh/settings/license)有配置生成器，可以直接生成这个文件。

### 参数说明

| 参数 | 说明 |
|------|------|
| `rebalance_interval` | 调仓检查间隔（秒），默认 600 |
| `rebalance_threshold` | 触发调仓的偏差阈值，默认 0.02 (2%) |
| `max_funding_rate` | 最大资金费率限制，默认 0.001 (0.1%) |
| `min_margin_ratio` | 最低保证金率警告，默认 0.5 (50%) |
| `maker_order.enabled` | 是否使用 Maker 挂单模式 |
| `split_order_enabled` | 是否启用大单拆分 |
| `split_order_threshold` | 拆单阈值（USD） |

### 云端功能

连接 [JLP Hedge SaaS](https://jlp.finance) 获得：

| 功能 | 说明 |
|------|------|
| 📊 实时仪表盘 | 在线查看净值、收益、持仓 |
| 🔔 通知推送 | Telegram / 企业微信告警 |
| 📜 运行日志 | 不登录服务器就能查看执行器日志 |
| ⚙️ 远程配置 | 平台上改过的策略参数从下一轮调仓开始生效，没改过的保持本地配置（[说明](docs/configuration.md#platform-settings)） |
| 📈 历史数据 | 净值曲线、调仓记录 |
| 🔄 多账户管理 | 终身版支持多账户 |

### 订阅计划

| 计划 | 价格 | 账户数 | 说明 |
|------|------|--------|------|
| 专业版（月付） | $29/月 | 1 | 个人用户 |
| 专业版（年付） | $288/年 | 1 | 个人用户（省钱） |
| 终身版 | $688 | 100 | 多账户支持 |

### 安全说明

- ✅ **私钥本地存储** - API 钱包私钥只存在你的服务器
- ✅ **开源代码** - 完整代码可审查
- ✅ **云端可选** - 可完全离线运行
- ✅ **非 root 运行** - Docker 以非特权用户运行

### 常见问题

**License 验证失败**
1. 检查 License Key 是否正确
2. 检查网络是否能访问 jlp.finance
3. 检查订阅是否已过期

**数据不上报**
1. 检查 `cloud.enabled` 是否为 `true`
2. 检查 `LICENSE_KEY` 环境变量
3. 查看日志是否有错误

### 相关链接

- 🌐 **官网**: [jlp.finance](https://jlp.finance)
- 📊 **仪表盘**: [jlp.finance/dashboard](https://jlp.finance/dashboard)
- 📖 **文档**: [jlp.finance/docs](https://jlp.finance/docs)
- ⚙️ **授权与部署**: [jlp.finance/settings/license](https://jlp.finance/zh/settings/license)

---

## Project Structure | 项目结构

```
jlp-hedge-trading/
├── clients/                 # API clients | API 客户端
│   └── asterdex_client.py   # AsterDex API
├── cloud/                   # Cloud module | 云端模块
│   ├── client.py            # Cloud API client | 云端 API 客户端
│   ├── license_manager.py   # License management | License 管理
│   ├── data_reporter.py     # Data reporting | 数据上报
│   ├── log_upload.py        # Log upload | 日志上传
│   └── config_sync.py       # Config sync | 配置同步
├── services/                # Business services | 业务服务
│   ├── order_executor.py    # Order execution | 订单执行
│   └── maker_order_executor.py
├── strategies/              # Trading strategies | 交易策略
│   └── delta_neutral.py     # Delta Neutral strategy
├── config/                  # Configuration | 配置文件
│   └── accounts.example.json
├── main.py                  # Main entry | 主程序
├── Dockerfile
├── docker-compose.yml
└── requirements.txt
```

## Support | 支持

- 📧 Email: support@jlp.finance
- 💬 Telegram: [JLP Hedge Community](https://t.me/jlphedge)

## License

MIT

---

© 2024 JLP Hedge. All rights reserved.

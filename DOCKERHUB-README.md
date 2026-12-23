# JLP Hedge Executor

**Delta Neutral Hedging for JLP Token** | **JLP 代币 Delta 中性对冲执行器**

---

## Overview | 概述

JLP Hedge Executor automatically hedges your JLP (Jupiter Liquidity Pool) token exposure by opening short positions on AsterDex, allowing you to earn JLP APR yield while minimizing directional risk.

JLP Hedge 执行器通过在 AsterDex 开空单自动对冲您的 JLP 代币敞口，让您在降低方向性风险的同时赚取 JLP APR 收益。

## Features | 功能特性

- **Delta Neutral Hedging** - Automatically hedge SOL/ETH/BTC exposure
- **Maker Order Execution** - Use limit orders to reduce trading fees
- **Cloud Dashboard** - Real-time monitoring at [jlp.finance](https://jlp.finance)
- **Multi-Account Support** - Lifetime plan supports up to 100 accounts

---

- **Delta 中性对冲** - 自动对冲 SOL/ETH/BTC 敞口
- **Maker 挂单模式** - 使用限价单降低交易手续费
- **云端仪表盘** - 在 [jlp.finance](https://jlp.finance) 实时监控
- **多账户支持** - 终身版支持最多 100 个账户

## Quick Start | 快速开始

### 1. Get License Key | 获取 License Key

Visit [jlp.finance](https://jlp.finance) to subscribe and get your license key.

访问 [jlp.finance](https://jlp.finance) 订阅并获取您的 License Key。

### 2. Create Config | 创建配置

Use the config generator on the [License page](https://jlp.finance/settings/license) to generate `accounts.json`, and save it as `~/jlp-hedge/data/accounts.json`.

使用[授权页](https://jlp.finance/zh/settings/license)的配置生成器生成 `accounts.json`，保存为 `~/jlp-hedge/data/accounts.json`。

### 3. Run with Docker | 使用 Docker 运行

```bash
# Create directories | 创建目录
mkdir -p ~/jlp-hedge/{data,logs}
cd ~/jlp-hedge

# The container runs as UID 1000 | 容器以 UID 1000 运行
chmod 600 data/accounts.json
sudo chown -R 1000:1000 data logs

# Run container | 运行容器
docker run -d \
  --name jlp-hedge-executor \
  --restart unless-stopped \
  --stop-timeout 30 \
  -e LICENSE_KEY="YOUR_LICENSE_KEY" \
  -v $(pwd)/data:/app/data \
  -v $(pwd)/logs:/app/logs \
  ring07c/jlphedge:1.2.11

# View logs | 查看日志
docker logs -f jlp-hedge-executor
```

### 4. Docker Compose (Recommended | 推荐)

```yaml
services:
  jlp-hedge:
    image: ring07c/jlphedge:1.2.11
    container_name: jlp-hedge-executor
    restart: unless-stopped
    stop_grace_period: 30s
    volumes:
      - ./data:/app/data
      - ./logs:/app/logs
    environment:
      - LICENSE_KEY=YOUR_LICENSE_KEY
      - CLOUD_API_URL=https://jlp.finance
      - LOG_LEVEL=INFO
```

## Environment Variables | 环境变量

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `LICENSE_KEY` | Yes | - | License key from jlp.finance |
| `CLOUD_API_URL` | No | `https://jlp.finance` | SaaS platform URL (license, data sync) |
| `HEDGE_API_URL` | No | `https://api.jlp.finance` | Hedge calculation API |
| `CLOUD_ENABLED` | No | `true` | Enable cloud features |
| `LOG_UPLOAD` | No | `true` | Upload run logs to the platform. Private keys, signatures and the License Key are removed first |
| `LOG_LEVEL` | No | `INFO` | Log level (DEBUG/INFO/WARNING/ERROR) |
| `TZ` | No | `Asia/Shanghai` | Timezone |

## Links | 相关链接

- **Website | 官网**: [jlp.finance](https://jlp.finance)
- **Dashboard | 仪表盘**: [jlp.finance/dashboard](https://jlp.finance/dashboard)
- **Documentation | 文档**: [jlp.finance/docs](https://jlp.finance/docs)
- **License and Deployment | 授权与部署**: [jlp.finance/settings/license](https://jlp.finance/settings/license)

## Security | 安全说明

- The API wallet private key is stored only on your server | API 钱包私钥只存在你的服务器
- Open source code for audit | 开源代码可审查
- Cloud features are optional | 云端功能可选
- Runs as non-root user | 以非 root 用户运行

## Support | 支持

- Email: support@jlp.finance
- Telegram: [JLP Hedge Community](https://t.me/jlphedge)

---

**License**: MIT

© 2024 JLP Hedge. All rights reserved.

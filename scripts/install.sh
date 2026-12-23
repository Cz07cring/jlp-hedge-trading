#!/bin/bash
# JLP Hedge Executor 一键安装脚本
# 使用方法:
#   基本安装: curl -fsSL https://jlp.finance/install.sh | sudo -E bash
#   预配置安装: sudo LICENSE_KEY="xxx" ASTERDEX_USER_ADDRESS="0x..." ASTERDEX_SIGNER_ADDRESS="0x..." bash -c "$(curl -fsSL https://jlp.finance/install.sh)"
#
# AsterDex V3 账户：
#   ASTERDEX_USER_ADDRESS   主钱包地址，EVM（0x...）或 Solana（需先在 AsterDex 入金）
#   ASTERDEX_SIGNER_ADDRESS API 钱包地址（0x...，Solana 主钱包也一样）
#   API 钱包私钥不通过环境变量传入（避免进入 shell 历史）：
#   安装时在服务器终端隐藏输入，或留空后自行编辑 data/accounts.json。
#
# 自建平台或测试环境可用 CLOUD_API_URL、HEDGE_API_URL 覆盖平台地址，正常安装不用设置。

set -Eeuo pipefail

# 颜色定义
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
BLUE='\033[0;34m'
CYAN='\033[0;36m'
NC='\033[0m'

# 预设环境变量（可通过命令行传入）
PRE_LICENSE_KEY="${LICENSE_KEY:-}"
PRE_USER_ADDRESS="${ASTERDEX_USER_ADDRESS:-}"
PRE_SIGNER_ADDRESS="${ASTERDEX_SIGNER_ADDRESS:-}"
# 生产只使用固定版本标签，不使用 latest
DEFAULT_DOCKER_IMAGE="ring07c/jlphedge:1.2.11"
PRE_DOCKER_IMAGE="${DOCKER_IMAGE:-$DEFAULT_DOCKER_IMAGE}"
PRE_ALLOW_UNPINNED_IMAGE="${ALLOW_UNPINNED_IMAGE:-false}"
PRE_AUTO_UPDATE="${AUTO_UPDATE:-false}"
PRIVATE_KEY_PLACEHOLDER="YOUR_API_WALLET_PRIVATE_KEY"
PRIVATE_KEY_PROVIDED=false
PRE_AUTO_UPDATE_INTERVAL="${AUTO_UPDATE_INTERVAL:-300}"
PRE_CLOUD_API_URL="${CLOUD_API_URL:-https://jlp.finance}"
PRE_HEDGE_API_URL="${HEDGE_API_URL:-https://api.jlp.finance}"
# 把运行日志上传到平台；留空时沿用上次安装的设置，首次安装默认开启
PRE_LOG_UPLOAD="${LOG_UPLOAD:-}"

# 拆单配置（可通过命令行传入）
PRE_SPLIT_ORDER_ENABLED="${SPLIT_ORDER_ENABLED:-true}"
PRE_SPLIT_ORDER_THRESHOLD="${SPLIT_ORDER_THRESHOLD:-1500}"
PRE_SPLIT_ORDER_MIN_VALUE="${SPLIT_ORDER_MIN_VALUE:-300}"
PRE_SPLIT_ORDER_MAX_VALUE="${SPLIT_ORDER_MAX_VALUE:-800}"

# 最小下单数量（可通过命令行传入）
PRE_MIN_ORDER_SIZE_SOL="${MIN_ORDER_SIZE_SOL:-8.0}"
PRE_MIN_ORDER_SIZE_ETH="${MIN_ORDER_SIZE_ETH:-0.1}"
PRE_MIN_ORDER_SIZE_BTC="${MIN_ORDER_SIZE_BTC:-0.01}"

# 标记是否需要重新登录
NEED_RELOGIN=false
# 启动失败时执行器先等 60 秒再退出，所以要观察超过 60 秒
START_TIMEOUT="${START_TIMEOUT:-90}"
COMPOSE_CMD=()
APT_WAIT_CONFIG=""

error_exit() {
    echo -e "${RED}Error: $*${NC}" >&2
    exit 1
}

warn() {
    echo -e "${YELLOW}$*${NC}"
}

is_truthy() {
    case "${1:-}" in
        true|TRUE|True|1|yes|YES|Yes|on|ON|On) return 0 ;;
        *) return 1 ;;
    esac
}

normalize_bool() {
    local value="$1"
    local name="$2"
    case "$value" in
        true|TRUE|True|1|yes|YES|Yes|on|ON|On) echo "true" ;;
        false|FALSE|False|0|no|NO|No|off|OFF|Off) echo "false" ;;
        *) error_exit "$name must be true or false" ;;
    esac
}

validate_number() {
    local value="$1"
    local name="$2"
    if [[ ! "$value" =~ ^[0-9]+([.][0-9]+)?$ ]]; then
        error_exit "$name must be a positive number"
    fi
}

validate_integer() {
    local value="$1"
    local name="$2"
    if [[ ! "$value" =~ ^[0-9]+$ ]]; then
        error_exit "$name must be a positive integer"
    fi
}

validate_json_string() {
    local value="$1"
    local name="$2"
    if [[ "$value" == *\"* || "$value" == *\\* || "$value" == *$'\n'* || "$value" == *$'\r'* ]]; then
        error_exit "$name contains unsupported characters"
    fi
}

validate_evm_address() {
    local value="$1"
    local name="$2"
    if [[ ! "$value" =~ ^0x[0-9a-fA-F]{40}$ ]]; then
        error_exit "$name must be an EVM address (0x followed by 40 hex characters)"
    fi
}

validate_url() {
    if [[ ! "$1" =~ ^https?://[A-Za-z0-9.-]+(:[0-9]+)?$ ]]; then
        error_exit "$2 must look like https://host or http://host:port"
    fi
}

# 主钱包可以是 EVM 或 Solana 地址；不回显填错的内容（可能误填了私钥）
validate_main_wallet() {
    local value="$1"
    local name="$2"
    if [[ ! "$value" =~ ^0x[0-9a-fA-F]{40}$ && ! "$value" =~ ^[1-9A-HJ-NP-Za-km-z]{32,44}$ ]]; then
        error_exit "$name must be a wallet address: EVM (0x followed by 40 hex characters) or Solana"
    fi
}

validate_private_key() {
    # 不回显私钥内容
    if [[ ! "$1" =~ ^(0x)?[0-9a-fA-F]{64}$ ]]; then
        error_exit "API wallet private key must be 64 hex characters (optional 0x prefix)"
    fi
}

validate_docker_image() {
    local image="$1"
    local tag=""
    local last="${image##*/}"
    if [[ "$last" == *:* ]]; then
        tag="${last##*:}"
    fi
    if [ -z "$tag" ] || [ "$tag" = "latest" ]; then
        if is_truthy "$PRE_ALLOW_UNPINNED_IMAGE"; then
            warn "Warning: DOCKER_IMAGE=$image is not a pinned version tag"
        else
            error_exit "DOCKER_IMAGE must use a pinned version tag (e.g. $DEFAULT_DOCKER_IMAGE), not latest. Set ALLOW_UNPINNED_IMAGE=true to override."
        fi
    fi
}

# 从终端读取（兼容 curl | bash：stdin 是脚本本身，不能直接 read）
read_tty() {
    local __var="$1"
    local prompt="$2"
    local silent="${3:-false}"
    local input=""
    # 无控制终端（CI、nohup 等）时按空输入处理
    if ! { exec 3< /dev/tty; } 2>/dev/null; then
        printf -v "$__var" '%s' ""
        return
    fi
    if [ "$silent" = true ]; then
        read -r -s -p "$prompt" input <&3 || true
        echo
    else
        read -r -p "$prompt" input <&3 || true
    fi
    exec 3<&-
    printf -v "$__var" '%s' "$input"
}

validate_config_values() {
    PRE_AUTO_UPDATE="$(normalize_bool "$PRE_AUTO_UPDATE" "AUTO_UPDATE")"
    PRE_LOG_UPLOAD="$(normalize_bool "$PRE_LOG_UPLOAD" "LOG_UPLOAD")"
    PRE_SPLIT_ORDER_ENABLED="$(normalize_bool "$PRE_SPLIT_ORDER_ENABLED" "SPLIT_ORDER_ENABLED")"

    validate_integer "$PRE_AUTO_UPDATE_INTERVAL" "AUTO_UPDATE_INTERVAL"
    validate_url "$PRE_CLOUD_API_URL" "CLOUD_API_URL"
    validate_url "$PRE_HEDGE_API_URL" "HEDGE_API_URL"
    validate_number "$PRE_SPLIT_ORDER_THRESHOLD" "SPLIT_ORDER_THRESHOLD"
    validate_number "$PRE_SPLIT_ORDER_MIN_VALUE" "SPLIT_ORDER_MIN_VALUE"
    validate_number "$PRE_SPLIT_ORDER_MAX_VALUE" "SPLIT_ORDER_MAX_VALUE"
    validate_number "$PRE_MIN_ORDER_SIZE_SOL" "MIN_ORDER_SIZE_SOL"
    validate_number "$PRE_MIN_ORDER_SIZE_ETH" "MIN_ORDER_SIZE_ETH"
    validate_number "$PRE_MIN_ORDER_SIZE_BTC" "MIN_ORDER_SIZE_BTC"

    validate_json_string "$LICENSE_KEY" "LICENSE_KEY"
    validate_main_wallet "$USER_ADDRESS" "ASTERDEX_USER_ADDRESS"
    validate_evm_address "$SIGNER_ADDRESS" "ASTERDEX_SIGNER_ADDRESS"
    if [ "$PRIVATE_KEY_PROVIDED" = true ]; then
        validate_private_key "$PRIVATE_KEY"
    fi
}

# Logo
echo -e "${CYAN}"
echo "     ██╗██╗     ██████╗     ██╗  ██╗███████╗██████╗  ██████╗ ███████╗"
echo "     ██║██║     ██╔══██╗    ██║  ██║██╔════╝██╔══██╗██╔════╝ ██╔════╝"
echo "     ██║██║     ██████╔╝    ███████║█████╗  ██║  ██║██║  ███╗█████╗  "
echo "██   ██║██║     ██╔═══╝     ██╔══██║██╔══╝  ██║  ██║██║   ██║██╔══╝  "
echo "╚█████╔╝███████╗██║         ██║  ██║███████╗██████╔╝╚██████╔╝███████╗"
echo " ╚════╝ ╚══════╝╚═╝         ╚═╝  ╚═╝╚══════╝╚═════╝  ╚═════╝ ╚══════╝"
echo -e "${NC}"
echo -e "${GREEN}JLP Hedge Executor - One-Click Installer${NC}"
echo "==========================================="
echo ""

# 获取实际用户（即使通过 sudo 运行）
if [ -n "${SUDO_USER:-}" ]; then
    REAL_USER="$SUDO_USER"
    REAL_HOME=$(getent passwd "$SUDO_USER" | cut -d: -f6)
else
    REAL_USER="${USER:-root}"
    REAL_HOME="${HOME:-/root}"
fi

if [ -z "${REAL_HOME:-}" ] || [ "$REAL_HOME" = "/" ]; then
    REAL_HOME="/root"
fi

# 安装目录（始终安装到实际用户的 home 目录）
INSTALL_DIR="$REAL_HOME/jlp-hedge"

# 检查操作系统
check_os() {
    if [[ "$OSTYPE" == "linux-gnu"* ]]; then
        OS="linux"
    elif [[ "$OSTYPE" == "darwin"* ]]; then
        OS="mac"
    else
        echo -e "${RED}Error: Unsupported operating system${NC}"
        exit 1
    fi
    echo -e "${GREEN}✓${NC} Operating System: $OS"
}

# Ubuntu 服务器一键安装需要 root；通过 sudo 保留环境变量即可。
ensure_root() {
    if [[ "$OS" == "linux" ]] && [ "${EUID:-$(id -u)}" -ne 0 ]; then
        error_exit "Please run as root. Recommended: curl -fsSL https://jlp.finance/install.sh | sudo -E bash"
    fi
}

# 新开的 Ubuntu 会在后台自动更新并占用 apt 锁几分钟，先等它结束。
# APT_CONFIG 对 get.docker.com 里的 apt-get 同样生效。
prepare_apt() {
    command -v apt-get &> /dev/null || return 0
    [ -z "$APT_WAIT_CONFIG" ] || return 0
    APT_WAIT_CONFIG="$(mktemp)"
    trap 'rm -f "$APT_WAIT_CONFIG"' EXIT
    echo 'DPkg::Lock::Timeout "600";' > "$APT_WAIT_CONFIG"
    export APT_CONFIG="$APT_WAIT_CONFIG" DEBIAN_FRONTEND=noninteractive

    local output attempt
    for attempt in {1..60}; do
        if output="$(LC_ALL=C apt-get update -qq 2>&1)"; then
            return 0
        fi
        if [[ "$output" != *"Could not get lock"* ]]; then
            warn "$output"
            return 0
        fi
        [ "$attempt" -ne 1 ] || warn "Another package update is running on this server; waiting for it to finish..."
        sleep 10
    done
    error_exit "Another package update is still running. Wait for it to finish, then run the installer again."
}

# 检查并安装 Docker
install_docker() {
    if command -v docker &> /dev/null; then
        echo -e "${GREEN}✓${NC} Docker is installed"
    else
        echo -e "${YELLOW}Docker not found. Installing...${NC}"
        
        if [[ "$OS" == "linux" ]]; then
            command -v curl &> /dev/null || error_exit "curl is required to install Docker"
            prepare_apt
            curl -fsSL https://get.docker.com | sh
            echo -e "${GREEN}✓${NC} Docker installed successfully"
        elif [[ "$OS" == "mac" ]]; then
            error_exit "Please install Docker Desktop from: https://www.docker.com/products/docker-desktop"
        fi
    fi

    if [[ "$OS" == "linux" ]] && command -v systemctl &> /dev/null; then
        systemctl enable --now docker >/dev/null 2>&1 || warn "Could not enable/start docker with systemctl; continuing"
    fi
    
    # 确保用户在 docker 组中（仅 Linux）
    if [[ "$OS" == "linux" ]]; then
        if ! groups "$REAL_USER" | grep -qw docker; then
            echo -e "${YELLOW}Adding $REAL_USER to docker group...${NC}"
            usermod -aG docker "$REAL_USER"
            NEED_RELOGIN=true
            echo -e "${GREEN}✓${NC} User added to docker group"
        fi
    fi
}

# 安装 Docker Compose 插件（Ubuntu/Debian）
install_docker_compose() {
    if [[ "$OS" != "linux" ]]; then
        return 1
    fi

    if command -v apt-get &> /dev/null; then
        echo -e "${YELLOW}Docker Compose not found. Installing...${NC}"
        prepare_apt
        # Docker 官方源的包名是 docker-compose-plugin；Ubuntu 自带源（docker.io）是 docker-compose-v2
        apt-get install -y docker-compose-plugin || apt-get install -y docker-compose-v2
        return 0
    fi

    return 1
}

# 检查 Docker Compose
check_docker_compose() {
    if docker compose version &> /dev/null; then
        COMPOSE_CMD=(docker compose)
        echo -e "${GREEN}✓${NC} Docker Compose plugin is available"
        return
    fi

    if command -v docker-compose &> /dev/null; then
        COMPOSE_CMD=(docker-compose)
        echo -e "${GREEN}✓${NC} Docker Compose is available"
        return
    fi

    install_docker_compose || error_exit "Docker Compose not found and could not be installed automatically"

    if docker compose version &> /dev/null; then
        COMPOSE_CMD=(docker compose)
        echo -e "${GREEN}✓${NC} Docker Compose plugin installed"
    elif command -v docker-compose &> /dev/null; then
        COMPOSE_CMD=(docker-compose)
        echo -e "${GREEN}✓${NC} Docker Compose installed"
    else
        error_exit "Docker Compose installation finished but compose is still unavailable"
    fi
}

# 创建安装目录
create_install_dir() {
    if [ -d "$INSTALL_DIR" ]; then
        echo -e "${YELLOW}Directory $INSTALL_DIR already exists${NC}"
        echo "Existing data will be preserved. Config files are backed up before replacement."
    fi
    
    mkdir -p "$INSTALL_DIR/data"
    mkdir -p "$INSTALL_DIR/logs"
    
    # 如果通过 sudo 运行，修复目录权限
    if [ -n "${SUDO_USER:-}" ]; then
        chown -R "$SUDO_USER:$SUDO_USER" "$INSTALL_DIR"
    fi
    
    echo -e "${GREEN}✓${NC} Created directory: $INSTALL_DIR"
}

backup_existing_file() {
    local file="$1"
    if [ -f "$file" ]; then
        local backup="${file}.bak.$(date +%Y%m%d%H%M%S)"
        cp "$file" "$backup"
        echo -e "${YELLOW}Backed up existing $(basename "$file") to $(basename "$backup")${NC}"
    fi
}

# 下载配置文件
download_files() {
    echo -e "${BLUE}Downloading configuration files...${NC}"
    
    # 下载 docker-compose.yml
    backup_existing_file "$INSTALL_DIR/docker-compose.yml"
    cat > "$INSTALL_DIR/docker-compose.yml" << EOF
services:
  jlp-hedge:
    image: \${DOCKER_IMAGE:-$PRE_DOCKER_IMAGE}
    container_name: jlp-hedge-executor
    # unless-stopped: 主机重启后自动恢复; 启动失败时程序先等 60 秒再退出, 限制重启频率
    # stop_grace_period: 退出时留 30 秒撤本执行器的挂单
    restart: unless-stopped
    stop_grace_period: 30s
    env_file:
      - .env
    volumes:
      - ./data:/app/data
      - ./logs:/app/logs
    logging:
      driver: "json-file"
      options:
        max-size: "10m"
        max-file: "3"
EOF

    if is_truthy "$PRE_AUTO_UPDATE"; then
        cat >> "$INSTALL_DIR/docker-compose.yml" << EOF

  watchtower:
    image: containrrr/watchtower:latest
    container_name: jlp-hedge-watchtower
    restart: unless-stopped
    volumes:
      - /var/run/docker.sock:/var/run/docker.sock
    command: jlp-hedge-executor --interval \${AUTO_UPDATE_INTERVAL:-$PRE_AUTO_UPDATE_INTERVAL} --cleanup
EOF
    fi
    
    echo -e "${GREEN}✓${NC} Downloaded docker-compose.yml"
}

# 重复安装时，如果 API 钱包地址没变，取出服务器上已保存的私钥；没有则输出空
saved_private_key() {
    local file="$INSTALL_DIR/data/accounts.json"
    [ -r "$file" ] || return 0
    awk -v signer="$SIGNER_ADDRESS" '
        /"signer_address"/ { same = index(tolower($0), "\"" tolower(signer) "\"") > 0 }
        same && /"private_key"/ { split($0, part, "\""); print part[4]; exit }
    ' "$file"
}

# 交互式配置（支持预填充）
configure_env() {
    echo ""
    echo -e "${CYAN}═══════════════════════════════════════════${NC}"
    echo -e "${CYAN}       Configuration Setup${NC}"
    echo -e "${CYAN}═══════════════════════════════════════════${NC}"
    echo ""
    
    # License Key
    echo -e "${YELLOW}Step 1/2: License Key${NC}"
    echo "Get your license key from: https://jlp.finance/settings/license"
    echo ""
    if [ -n "$PRE_LICENSE_KEY" ]; then
        LICENSE_KEY="$PRE_LICENSE_KEY"
        echo -e "${GREEN}✓${NC} License Key: ${LICENSE_KEY:0:8}...${LICENSE_KEY: -4} (pre-configured)"
    else
        read_tty LICENSE_KEY "Enter your LICENSE_KEY: "
    fi

    if [ -z "$LICENSE_KEY" ]; then
        error_exit "License key is required"
    fi

    echo ""

    # AsterDex V3
    echo -e "${YELLOW}Step 2/2: AsterDex V3 Account${NC}"
    echo "Main wallet must have deposited on AsterDex first (otherwise V3 returns -5050)."
    echo "Create an API wallet at: https://www.asterdex.com/en/api-management"
    echo ""

    if [ -n "$PRE_USER_ADDRESS" ]; then
        USER_ADDRESS="$PRE_USER_ADDRESS"
        validate_main_wallet "$USER_ADDRESS" "ASTERDEX_USER_ADDRESS"
        echo -e "${GREEN}✓${NC} Main wallet: $USER_ADDRESS (pre-configured)"
    else
        read_tty USER_ADDRESS "Enter your main wallet address (EVM 0x... or Solana): "
    fi

    if [ -n "$PRE_SIGNER_ADDRESS" ]; then
        SIGNER_ADDRESS="$PRE_SIGNER_ADDRESS"
        echo -e "${GREEN}✓${NC} API wallet: $SIGNER_ADDRESS (pre-configured)"
    else
        read_tty SIGNER_ADDRESS "Enter your API wallet address (0x...): "
    fi

    if [ -z "$USER_ADDRESS" ] || [ -z "$SIGNER_ADDRESS" ]; then
        error_exit "Main wallet address and API wallet address are required"
    fi
    # 先查地址，避免输完私钥才发现地址填错
    validate_main_wallet "$USER_ADDRESS" "ASTERDEX_USER_ADDRESS"
    validate_evm_address "$SIGNER_ADDRESS" "ASTERDEX_SIGNER_ADDRESS"

    local saved_key
    saved_key="$(saved_private_key)"
    [[ "$saved_key" =~ ^(0x)?[0-9a-fA-F]{64}$ ]] || saved_key=""

    echo "API wallet private key stays on this server only (data/accounts.json, mode 600)."
    if [ -n "$saved_key" ]; then
        echo "This server already has the private key of this API wallet. Leave empty to keep it."
    else
        echo "Leave empty to fill it into data/accounts.json yourself later."
    fi
    read_tty PRIVATE_KEY "Enter API wallet private key (hidden, optional): " true
    if [ -z "$PRIVATE_KEY" ] && [ -n "$saved_key" ]; then
        PRIVATE_KEY="$saved_key"
        echo -e "${GREEN}✓${NC} Keeping the saved private key"
    fi
    if [ -n "$PRIVATE_KEY" ]; then
        PRIVATE_KEY_PROVIDED=true
    else
        PRIVATE_KEY="$PRIVATE_KEY_PLACEHOLDER"
    fi

    # 下面会重写 .env：用户关过日志上传时，重装后要保持关闭
    if [ -z "$PRE_LOG_UPLOAD" ] && [ -f "$INSTALL_DIR/.env" ]; then
        PRE_LOG_UPLOAD="$(sed -n 's/^LOG_UPLOAD=//p' "$INSTALL_DIR/.env" | tail -n 1 | tr -d "\"' \r")"
    fi
    PRE_LOG_UPLOAD="${PRE_LOG_UPLOAD:-true}"

    validate_config_values

    # 配置文件含 License Key / 私钥，仅所有者可读写
    umask 077

    # 创建 .env 文件
    backup_existing_file "$INSTALL_DIR/.env"
    cat > "$INSTALL_DIR/.env" << EOF
# JLP Hedge Executor Configuration
# Generated by install script on $(date)

# License (Required)
LICENSE_KEY=$LICENSE_KEY
CLOUD_API_URL=$PRE_CLOUD_API_URL
DOCKER_IMAGE=$PRE_DOCKER_IMAGE
AUTO_UPDATE=$PRE_AUTO_UPDATE
AUTO_UPDATE_INTERVAL=$PRE_AUTO_UPDATE_INTERVAL

# Logging
LOG_LEVEL=INFO
LOG_UPLOAD=$PRE_LOG_UPLOAD
TZ=Asia/Shanghai

# Order Splitting Config
SPLIT_ORDER_ENABLED=$PRE_SPLIT_ORDER_ENABLED
SPLIT_ORDER_THRESHOLD=$PRE_SPLIT_ORDER_THRESHOLD
SPLIT_ORDER_MIN_VALUE=$PRE_SPLIT_ORDER_MIN_VALUE
SPLIT_ORDER_MAX_VALUE=$PRE_SPLIT_ORDER_MAX_VALUE

# Min Order Size
MIN_ORDER_SIZE_SOL=$PRE_MIN_ORDER_SIZE_SOL
MIN_ORDER_SIZE_ETH=$PRE_MIN_ORDER_SIZE_ETH
MIN_ORDER_SIZE_BTC=$PRE_MIN_ORDER_SIZE_BTC
EOF
    
    # 创建 accounts.json 配置文件（放在 data 目录）
    backup_existing_file "$INSTALL_DIR/data/accounts.json"
    cat > "$INSTALL_DIR/data/accounts.json" << EOF
{
  "accounts": [
    {
      "name": "Main Account",
      "enabled": true,
      "asterdex": {
        "chain": "evm",
        "user_address": "$USER_ADDRESS",
        "signer_address": "$SIGNER_ADDRESS",
        "private_key": "$PRIVATE_KEY"
      },
      "trading": {
        "leverage": 1,
        "slippage": 0.001,
        "min_order_size": {
          "SOL": $PRE_MIN_ORDER_SIZE_SOL,
          "ETH": $PRE_MIN_ORDER_SIZE_ETH,
          "BTC": $PRE_MIN_ORDER_SIZE_BTC
        },
        "maker_order": {
          "enabled": true,
          "order_timeout": 5.0,
          "total_timeout": 600,
          "split_order_enabled": $PRE_SPLIT_ORDER_ENABLED,
          "split_order_threshold": $PRE_SPLIT_ORDER_THRESHOLD,
          "split_order_min_value": $PRE_SPLIT_ORDER_MIN_VALUE,
          "split_order_max_value": $PRE_SPLIT_ORDER_MAX_VALUE
        }
      }
    }
  ],
  "global": {
    "hedge_api_url": "$PRE_HEDGE_API_URL",
    "rebalance_interval": 600,
    "rebalance_threshold": 0.02,
    "max_funding_rate": 0.001,
    "min_margin_ratio": 0.5,
    "max_daily_loss": 0.02
  },
  "cloud": {
    "enabled": true,
    "api_url": "$PRE_CLOUD_API_URL",
    "license_key": "$LICENSE_KEY",
    "report_interval": 300,
    "sync_interval": 300
  }
}
EOF

    chmod 600 "$INSTALL_DIR/.env" "$INSTALL_DIR/data/accounts.json"
    # 备份文件同样可能含密钥
    find "$INSTALL_DIR" "$INSTALL_DIR/data" -maxdepth 1 -name '*.bak.*' -exec chmod 600 {} + 2>/dev/null || true

    echo -e "${GREEN}✓${NC} Configuration saved to $INSTALL_DIR/.env"
    echo -e "${GREEN}✓${NC} Account config saved to $INSTALL_DIR/data/accounts.json"
}

# 生成并保存 device_id
generate_device_id() {
    DEVICE_ID_FILE="$INSTALL_DIR/data/.device_id"
    
    if [ -f "$DEVICE_ID_FILE" ]; then
        DEVICE_ID=$(cat "$DEVICE_ID_FILE")
        return
    fi
    
    local machine_id
    machine_id="$(cat /etc/machine-id 2>/dev/null || hostname || echo unknown)"
    DEVICE_ID=$(printf "%s" "$(hostname)-$(uname -m)-$machine_id" | sha256sum | cut -c1-32)
    
    echo "$DEVICE_ID" > "$DEVICE_ID_FILE"
    echo -e "${GREEN}✓${NC} Device ID generated: ${DEVICE_ID:0:8}..."
}

# 验证 License
verify_license() {
    echo ""
    echo -e "${BLUE}Verifying license...${NC}"
    
    generate_device_id
    
    RESPONSE=$(curl -s -X POST "$PRE_CLOUD_API_URL/api/hedge/verify" \
        -H "Content-Type: application/json" \
        -d "{\"license_key\": \"$LICENSE_KEY\", \"device_id\": \"$DEVICE_ID\"}" 2>/dev/null || echo '{"valid":false}')
    
    if echo "$RESPONSE" | grep -q '"valid":true'; then
        echo -e "${GREEN}✓${NC} License verified successfully!"
    elif echo "$RESPONSE" | grep -q '"error"'; then
        # 服务端明确拒绝（如 bound_device、License 不存在/过期）：停止安装，不启动容器
        ERROR_MSG=$(echo "$RESPONSE" | grep -o '"error":"[^"]*"' | head -1)
        echo -e "${RED}✗${NC} License rejected by server: ${ERROR_MSG}"
        if echo "$RESPONSE" | grep -q '"bound_device"'; then
            BOUND=$(echo "$RESPONSE" | grep -o '"bound_device":"[^"]*"' | head -1)
            echo "  ${BOUND}"
            echo "  This license is bound to another device. Unbind it in the web panel first, then re-run install."
        fi
        exit 1
    else
        echo -e "${YELLOW}⚠${NC} Could not verify license (this may be normal for first-time setup)"
        echo "  The executor will verify the license when it starts"
    fi
}

# 容器内运行用户 hedge 的 UID（见 Dockerfile: useradd -u 1000 hedge）
CONTAINER_UID=1000

# data/、logs/ 交给容器用户；accounts.json 为 600，只有所有者能读
fix_permissions() {
    if [ -n "${SUDO_USER:-}" ]; then
        chown -R "$SUDO_USER:$SUDO_USER" "$INSTALL_DIR"
    fi
    if [ "${EUID:-$(id -u)}" -eq 0 ]; then
        chown -R "$CONTAINER_UID:$CONTAINER_UID" "$INSTALL_DIR/data" "$INSTALL_DIR/logs" \
            || warn "Could not chown data/ and logs/ to UID $CONTAINER_UID"
    elif [ "$(id -u)" -ne "$CONTAINER_UID" ] && [[ "$OS" == "linux" ]]; then
        warn "data/ is not owned by UID $CONTAINER_UID; the container may not be able to read accounts.json"
    fi
}

# 0 = 已运行，1 = 启动失败，2 = 超时仍无法判断
wait_until_running() {
    local since="$1" logs deadline=$((SECONDS + START_TIMEOUT))
    while [ "$SECONDS" -lt "$deadline" ]; do
        logs="$(docker logs --since "$since" jlp-hedge-executor 2>&1 || true)"
        # 日志文案来自执行器 main.py
        case "$logs" in
            *机器人开始运行*) return 0 ;;
            *启动失败*) return 1 ;;
        esac
        # 崩溃后 Docker 会重启容器，重启计数随之增加
        if [ "$(docker inspect -f '{{.State.Running}} {{.RestartCount}}' jlp-hedge-executor 2> /dev/null)" != "true 0" ]; then
            return 1
        fi
        sleep 2
    done
    return 2
}

# 启动服务
start_service() {
    echo ""
    echo -e "${BLUE}Starting JLP Hedge Executor...${NC}"
    
    cd "$INSTALL_DIR"

    # 拉取固定版本镜像
    docker pull "$PRE_DOCKER_IMAGE"

    if [ "$PRIVATE_KEY_PROVIDED" != true ]; then
        EXECUTOR_STARTED=false
        warn "API wallet private key not set; executor NOT started."
        echo "  1. Edit $INSTALL_DIR/data/accounts.json and replace $PRIVATE_KEY_PLACEHOLDER"
        echo "  2. Start: cd $INSTALL_DIR && ${COMPOSE_CMD[*]} up -d --force-recreate"
        if [ "$(docker inspect -f '{{.State.Running}}' jlp-hedge-executor 2> /dev/null)" = "true" ]; then
            warn "The previous executor is still running with its old configuration until you do this."
        fi
        return
    fi

    # 先删旧容器再启动：只改 accounts.json 时 Compose 看不出变化，会继续用旧配置；
    # 上次安装中断留下的半成品容器、以前启用过的 Watchtower 也在这里清掉
    local since result=0
    "${COMPOSE_CMD[@]}" down --remove-orphans
    since="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
    "${COMPOSE_CMD[@]}" up -d
    EXECUTOR_STARTED=true

    echo "Waiting for the executor to connect to the platform and AsterDex (up to ${START_TIMEOUT}s)..."
    wait_until_running "$since" || result=$?
    if [ "$result" -eq 1 ]; then
        echo -e "${RED}The executor did not start. Last log lines:${NC}" >&2
        docker logs --since "$since" --tail 15 jlp-hedge-executor >&2 || true
        echo "" >&2
        echo "It retries about once a minute. Fix the cause shown above, then run the installer again." >&2
        error_exit "JLP Hedge Executor is not running"
    elif [ "$result" -eq 2 ]; then
        warn "The container is running, but startup could not be confirmed yet. Check: docker logs -f jlp-hedge-executor"
    else
        echo -e "${GREEN}✓${NC} JLP Hedge Executor is running"
    fi
}

# 显示完成信息
show_completion() {
    echo ""
    echo -e "${GREEN}═══════════════════════════════════════════${NC}"
    echo -e "${GREEN}     Installation Complete!${NC}"
    echo -e "${GREEN}═══════════════════════════════════════════${NC}"
    echo ""
    echo -e "Installation directory: ${CYAN}$INSTALL_DIR${NC}"
    echo ""
    echo -e "${YELLOW}Useful Commands:${NC}"
    echo "  View logs:      cd $INSTALL_DIR && docker compose logs -f"
    echo "  Stop:           cd $INSTALL_DIR && docker compose down"
    echo "  Restart:        cd $INSTALL_DIR && docker compose restart"
    echo "  Image:          $PRE_DOCKER_IMAGE (change DOCKER_IMAGE in .env to upgrade)"
    echo "  Update:         curl -fsSL https://jlp.finance/update.sh | bash"
    echo "  Web upgrades:   curl -fsSL https://jlp.finance/enable-updates.sh | sudo -E bash  (optional: approve new versions on the web page)"
    if [ "${EXECUTOR_STARTED:-false}" != true ]; then
        echo -e "  ${YELLOW}Status:         not started (fill private key in data/accounts.json first)${NC}"
    fi
    if is_truthy "$PRE_AUTO_UPDATE"; then
        echo "  Auto update:    enabled (Watchtower checks every ${PRE_AUTO_UPDATE_INTERVAL}s)"
    else
        echo "  Auto update:    disabled"
    fi
    echo ""
    echo -e "${YELLOW}Configuration:${NC}"
    echo "  Edit config:    sudo nano $INSTALL_DIR/data/accounts.json  (owned by UID $CONTAINER_UID, mode 600)"
    echo "  Edit .env:      nano $INSTALL_DIR/.env"
    echo "  Multi-account:  Add more entries to 'accounts' array in accounts.json"
    echo ""
    echo -e "${YELLOW}Monitor & Notifications:${NC}"
    echo "  Dashboard:      https://jlp.finance/dashboard"
    echo "  Notifications:  https://jlp.finance/hedge/config"
    if is_truthy "$PRE_LOG_UPLOAD"; then
        echo "  Run logs:       uploaded without private keys, see https://jlp.finance/hedge/logs  (LOG_UPLOAD=false in .env turns this off)"
    else
        echo "  Run logs:       stay on this server (LOG_UPLOAD=false)"
    fi
    echo ""
    
    # 如果需要重新登录才能使用 docker
    if [ "$NEED_RELOGIN" = true ]; then
        echo -e "${YELLOW}════════════════════════════════════════════${NC}"
        echo -e "${YELLOW}  IMPORTANT: Please log out and back in${NC}"
        echo -e "${YELLOW}  to use docker without sudo${NC}"
        echo -e "${YELLOW}════════════════════════════════════════════${NC}"
        echo ""
        echo "  After re-login, run: cd ~/jlp-hedge && docker compose logs -f"
        echo ""
    fi
    
    echo -e "${CYAN}Need help? Contact: support@jlp.finance${NC}"
    echo ""
}

# 主流程
main() {
    echo "Starting installation..."
    echo ""
    
    check_os
    ensure_root
    validate_docker_image "$PRE_DOCKER_IMAGE"
    install_docker
    check_docker_compose
    create_install_dir
    download_files
    configure_env
    verify_license
    fix_permissions
    start_service
    show_completion
}

# 运行（JLP_INSTALL_SOURCE_ONLY=1 时只加载函数，供测试使用）
if [ "${JLP_INSTALL_SOURCE_ONLY:-}" != "1" ]; then
    main
fi

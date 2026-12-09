#!/bin/bash
# JLP Hedge Executor 一键安装脚本
# 使用方法:
#   基本安装: curl -fsSL https://jlp.finance/install.sh | sudo -E bash
#   预配置安装: sudo LICENSE_KEY="xxx" ASTERDEX_API_KEY="xxx" ASTERDEX_API_SECRET="xxx" WALLET_ADDRESS="xxx" bash -c "$(curl -fsSL https://jlp.finance/install.sh)"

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
PRE_API_KEY="${ASTERDEX_API_KEY:-}"
PRE_API_SECRET="${ASTERDEX_API_SECRET:-}"
PRE_WALLET_ADDRESS="${WALLET_ADDRESS:-}"
PRE_DOCKER_IMAGE="${DOCKER_IMAGE:-ring07c/jlphedge:latest}"
PRE_AUTO_UPDATE="${AUTO_UPDATE:-true}"
PRE_AUTO_UPDATE_INTERVAL="${AUTO_UPDATE_INTERVAL:-300}"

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
COMPOSE_CMD=()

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

validate_config_values() {
    PRE_AUTO_UPDATE="$(normalize_bool "$PRE_AUTO_UPDATE" "AUTO_UPDATE")"
    PRE_SPLIT_ORDER_ENABLED="$(normalize_bool "$PRE_SPLIT_ORDER_ENABLED" "SPLIT_ORDER_ENABLED")"

    validate_integer "$PRE_AUTO_UPDATE_INTERVAL" "AUTO_UPDATE_INTERVAL"
    validate_number "$PRE_SPLIT_ORDER_THRESHOLD" "SPLIT_ORDER_THRESHOLD"
    validate_number "$PRE_SPLIT_ORDER_MIN_VALUE" "SPLIT_ORDER_MIN_VALUE"
    validate_number "$PRE_SPLIT_ORDER_MAX_VALUE" "SPLIT_ORDER_MAX_VALUE"
    validate_number "$PRE_MIN_ORDER_SIZE_SOL" "MIN_ORDER_SIZE_SOL"
    validate_number "$PRE_MIN_ORDER_SIZE_ETH" "MIN_ORDER_SIZE_ETH"
    validate_number "$PRE_MIN_ORDER_SIZE_BTC" "MIN_ORDER_SIZE_BTC"

    validate_json_string "$LICENSE_KEY" "LICENSE_KEY"
    validate_json_string "$ASTERDEX_API_KEY" "ASTERDEX_API_KEY"
    validate_json_string "$ASTERDEX_API_SECRET" "ASTERDEX_API_SECRET"
    validate_json_string "$WALLET_ADDRESS" "WALLET_ADDRESS"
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

# 检查并安装 Docker
install_docker() {
    if command -v docker &> /dev/null; then
        echo -e "${GREEN}✓${NC} Docker is installed"
    else
        echo -e "${YELLOW}Docker not found. Installing...${NC}"
        
        if [[ "$OS" == "linux" ]]; then
            command -v curl &> /dev/null || error_exit "curl is required to install Docker"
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
        echo -e "${YELLOW}Docker Compose not found. Installing docker-compose-plugin...${NC}"
        apt-get update
        apt-get install -y docker-compose-plugin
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
    restart: always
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

# 交互式配置（支持预填充）
configure_env() {
    echo ""
    echo -e "${CYAN}═══════════════════════════════════════════${NC}"
    echo -e "${CYAN}       Configuration Setup${NC}"
    echo -e "${CYAN}═══════════════════════════════════════════${NC}"
    echo ""
    
    # 检查是否有预填充配置
    if [ -n "$PRE_LICENSE_KEY" ] && [ -n "$PRE_API_KEY" ] && [ -n "$PRE_API_SECRET" ] && [ -n "$PRE_WALLET_ADDRESS" ]; then
        echo -e "${GREEN}✓${NC} Pre-configured credentials detected!"
        LICENSE_KEY="$PRE_LICENSE_KEY"
        ASTERDEX_API_KEY="$PRE_API_KEY"
        ASTERDEX_API_SECRET="$PRE_API_SECRET"
        WALLET_ADDRESS="$PRE_WALLET_ADDRESS"
    else
        # License Key
        echo -e "${YELLOW}Step 1/2: License Key${NC}"
        echo "Get your license key from: https://jlp.finance/settings/license"
        echo ""
        if [ -n "$PRE_LICENSE_KEY" ]; then
            LICENSE_KEY="$PRE_LICENSE_KEY"
            echo -e "${GREEN}✓${NC} License Key: ${LICENSE_KEY:0:8}...${LICENSE_KEY: -4} (pre-configured)"
        else
            read -r -p "Enter your LICENSE_KEY: " LICENSE_KEY
        fi
        
        if [ -z "$LICENSE_KEY" ]; then
            echo -e "${RED}Error: License key is required${NC}"
            exit 1
        fi
        
        echo ""
        
        # AsterDex API
        echo -e "${YELLOW}Step 2/2: AsterDex API Credentials${NC}"
        echo "Get your API keys from: https://www.asterdex.com/en/api-management"
        echo ""
        
        if [ -n "$PRE_API_KEY" ]; then
            ASTERDEX_API_KEY="$PRE_API_KEY"
            echo -e "${GREEN}✓${NC} API Key: (pre-configured)"
        else
            read -r -p "Enter your ASTERDEX_API_KEY: " ASTERDEX_API_KEY
        fi
        
        if [ -n "$PRE_API_SECRET" ]; then
            ASTERDEX_API_SECRET="$PRE_API_SECRET"
            echo -e "${GREEN}✓${NC} API Secret: (pre-configured)"
        else
            read -r -s -p "Enter your ASTERDEX_API_SECRET: " ASTERDEX_API_SECRET
            echo
        fi
        
        if [ -z "$ASTERDEX_API_KEY" ] || [ -z "$ASTERDEX_API_SECRET" ]; then
            echo -e "${RED}Error: AsterDex API credentials are required${NC}"
            exit 1
        fi
        
        if [ -n "$PRE_WALLET_ADDRESS" ]; then
            WALLET_ADDRESS="$PRE_WALLET_ADDRESS"
        else
            read -r -p "Enter your Wallet Address: " WALLET_ADDRESS
        fi
        
        if [ -z "$WALLET_ADDRESS" ]; then
            echo -e "${RED}Error: Wallet address is required${NC}"
            exit 1
        fi
    fi
    
    validate_config_values
    
    # 创建 .env 文件
    backup_existing_file "$INSTALL_DIR/.env"
    cat > "$INSTALL_DIR/.env" << EOF
# JLP Hedge Executor Configuration
# Generated by install script on $(date)

# License (Required)
LICENSE_KEY=$LICENSE_KEY
CLOUD_API_URL=https://jlp.finance
DOCKER_IMAGE=$PRE_DOCKER_IMAGE
AUTO_UPDATE=$PRE_AUTO_UPDATE
AUTO_UPDATE_INTERVAL=$PRE_AUTO_UPDATE_INTERVAL

# Logging
LOG_LEVEL=INFO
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
        "chain": "solana",
        "user_address": "$WALLET_ADDRESS",
        "api_key": "$ASTERDEX_API_KEY",
        "api_secret": "$ASTERDEX_API_SECRET"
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
    "hedge_api_url": "https://api.jlp.finance",
    "rebalance_interval": 600,
    "rebalance_threshold": 0.02,
    "max_funding_rate": 0.001,
    "min_margin_ratio": 0.5,
    "max_daily_loss": 0.02
  },
  "cloud": {
    "enabled": true,
    "api_url": "https://jlp.finance",
    "license_key": "$LICENSE_KEY",
    "report_interval": 300,
    "sync_interval": 300
  }
}
EOF
    
    # 如果通过 sudo 运行，修复配置文件权限
    if [ -n "${SUDO_USER:-}" ]; then
        chown -R "$SUDO_USER:$SUDO_USER" "$INSTALL_DIR"
    fi
    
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
    
    RESPONSE=$(curl -s -X POST "https://jlp.finance/api/hedge/verify" \
        -H "Content-Type: application/json" \
        -d "{\"license_key\": \"$LICENSE_KEY\", \"device_id\": \"$DEVICE_ID\"}" 2>/dev/null || echo '{"valid":false}')
    
    if echo "$RESPONSE" | grep -q '"valid":true'; then
        echo -e "${GREEN}✓${NC} License verified successfully!"
    else
        echo -e "${YELLOW}⚠${NC} Could not verify license (this may be normal for first-time setup)"
        echo "  The executor will verify the license when it starts"
    fi
}

# 启动服务
start_service() {
    echo ""
    echo -e "${BLUE}Starting JLP Hedge Executor...${NC}"
    
    cd "$INSTALL_DIR"
    
    # 拉取最新镜像
    docker pull "$PRE_DOCKER_IMAGE"
    
    # 启动服务
    "${COMPOSE_CMD[@]}" up -d
    
    echo -e "${GREEN}✓${NC} JLP Hedge Executor started!"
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
    echo "  Update:         curl -fsSL https://jlp.finance/update.sh | bash"
    if is_truthy "$PRE_AUTO_UPDATE"; then
        echo "  Auto update:    enabled (Watchtower checks every ${PRE_AUTO_UPDATE_INTERVAL}s)"
    else
        echo "  Auto update:    disabled"
    fi
    echo ""
    echo -e "${YELLOW}Configuration:${NC}"
    echo "  Edit config:    nano $INSTALL_DIR/data/accounts.json"
    echo "  Edit .env:      nano $INSTALL_DIR/.env"
    echo "  Multi-account:  Add more entries to 'accounts' array in accounts.json"
    echo ""
    echo -e "${YELLOW}Monitor & Notifications:${NC}"
    echo "  Dashboard:      https://jlp.finance/dashboard"
    echo "  Notifications:  https://jlp.finance/hedge/config"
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
    install_docker
    check_docker_compose
    create_install_dir
    download_files
    configure_env
    verify_license
    start_service
    show_completion
}

# 运行
main

#!/bin/bash
set -e

# ==========================================
# 🔧 CONFIGURATION
# ==========================================
REPO_URL="https://github.com/sisqodataclub/empire-orchestrator.git"
PROJECT_DIR="/opt/empire-orchestrator"
DOMAIN_NAME="aiapi.franciscodes.com"
CLEAN_STATE=false

for arg in "$@"; do
    case "$arg" in
        --clean-state) CLEAN_STATE=true ;;
    esac
done

# Colors
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
BLUE='\033[0;34m'
NC='\033[0m'

echo -e "${BLUE}🚀 Deploying Empire Orchestration API to ${DOMAIN_NAME}...${NC}"

# 1. Ensure Docker network exists (exact match)
if ! docker network inspect proxy_network >/dev/null 2>&1; then
    echo -e "${YELLOW}⚠️  Network 'proxy_network' not found. Creating...${NC}"
    docker network create proxy_network
fi

# 2. Clone or update repo
if [ ! -d "$PROJECT_DIR" ]; then
    echo -e "${BLUE}📂 Cloning repository...${NC}"
    git clone "$REPO_URL" "$PROJECT_DIR"
    cd "$PROJECT_DIR"
else
    echo -e "${BLUE}📂 Updating repository...${NC}"
    cd "$PROJECT_DIR"
    git fetch --all
    git reset --hard origin/main
    git clean -fd
fi

# 3. Validate .env exists
if [ ! -f ".env" ]; then
    echo -e "${RED}❌ .env file missing!${NC}"
    if [ -f ".env.example" ]; then
        cp .env.example .env
        echo -e "${YELLOW}📝 Created .env from .env.example – please edit it and run again.${NC}"
        exit 1
    else
        echo -e "${RED}❌ No .env or .env.example found.${NC}"
        exit 1
    fi
fi

# 4. Clean old mission state (only when explicitly requested with --clean-state)
if [ "$CLEAN_STATE" = true ]; then
    echo -e "${YELLOW}🧹 Cleaning old mission state...${NC}"
    rm -rf data/workspaces/org_*/ai_civilization/scratch/mission_*
    rm -f data/workspaces/org_*/ai_civilization/plan.md
else
    echo -e "${BLUE}ℹ️  Keeping existing mission state (pass --clean-state to wipe).${NC}"
fi

# 5. Build BEFORE swapping (uses Docker layer cache)
echo -e "${BLUE}🛠️ Building new images...${NC}"
docker compose build api-new telegram-bot

echo -e "${BLUE}🚀 Starting containers...${NC}"
docker compose up -d --remove-orphans api-new telegram-bot steel-browser

# 6. Health check (new multi-tenant API on port 8001, fails fast on crash/unhealthy)
echo -e "${BLUE}⏳ Waiting for service to become healthy...${NC}"
for i in {1..30}; do
    STATUS=$(docker inspect --format '{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}' empire-api-new 2>/dev/null || echo "missing")
    STATE=$(docker inspect --format '{{.State.Status}}' empire-api-new 2>/dev/null || echo "missing")

    if [ "$STATUS" = "healthy" ]; then
        echo -e "${GREEN}✅ empire-api-new is healthy!${NC}"
        break
    elif [ "$STATUS" = "unhealthy" ] || [ "$STATE" = "exited" ] || [ "$STATE" = "dead" ] || [ "$STATE" = "restarting" ]; then
        echo -e "\n${RED}❌ empire-api-new failed (state=${STATE}, health=${STATUS}).${NC}"
        docker logs empire-api-new --tail 50
        exit 1
    elif [ "$i" -eq 30 ]; then
        echo -e "\n${RED}❌ Service did not become healthy in time.${NC}"
        docker logs empire-api-new --tail 50
        exit 1
    else
        echo -n "."
        sleep 2
    fi
done

# 7. Verify all 3 services are running (not crashed or restarting)
for svc in empire-api-new empire-telegram-bot steel-browser; do
    STATE=$(docker inspect --format '{{.State.Status}}' "$svc" 2>/dev/null || echo "missing")
    if [ "$STATE" != "running" ]; then
        echo -e "${RED}❌ Container '${svc}' is not running (state=${STATE})!${NC}"
        docker logs "$svc" --tail 50
        exit 1
    fi
done

# 8. Final instructions for Nginx Proxy Manager
SERVER_IP=$(curl -s --max-time 3 ifconfig.me || echo "<SERVER_IP>")
echo ""
echo -e "${GREEN}🎉 Deployment complete!${NC}"
echo -e "${BLUE}📋 Next step in Nginx Proxy Manager:${NC}"
echo "1. Go to http://${SERVER_IP}:81"
echo "2. Add Proxy Host:"
echo "   - Domain: ${DOMAIN_NAME}"
echo "   - Scheme: http"
echo "   - Forward Hostname: empire-api-new"
echo "   - Forward Port: 8001"
echo "3. SSL: Request Let's Encrypt certificate"
echo ""
echo -e "${GREEN}🌐 Your API will be available at https://${DOMAIN_NAME}${NC}"

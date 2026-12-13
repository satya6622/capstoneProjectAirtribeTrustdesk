#!/bin/sh
set -eu
cd "$(dirname "$0")/../.."

umask 077
agent_password=$(openssl rand -hex 16)
manager_password=$(openssl rand -hex 16)
jwt_secret=$(openssl rand -hex 32)

set -C
cat > .env.aws <<CONFIG
AGENT_PASSWORD=$agent_password
MANAGER_PASSWORD=$manager_password
JWT_SECRET=$jwt_secret
AI_PROVIDER=demo
LOCAL_SAFETY_MODELS=false
LOCAL_RERANKER=false
CONFIG
printf '%s\n' 'Created .env.aws with separate agent and manager passwords.'

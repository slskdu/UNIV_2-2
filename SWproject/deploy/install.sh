#!/bin/bash
# 새 Ubuntu 24.04 VM에 시장 분석 서버를 같은 구성으로 설치(서버를 잃었을 때 복구용). 코드 폴더(~/market)에서 실행:
#   bash deploy/install.sh                          # 설치·실행
#   RESTORE=/path/redis-YYYY-MM-DD.rdb bash deploy/install.sh   # 설치 + 백업 복원
# 하는 일: 스왑 2GB → Docker → 방화벽 80·443(iptables, 저장) → .env 확인 → (복원) → docker compose 실행 → 매일 백업 cron.
# .env(토스·AI 키, 초대 코드, SITE_DOMAIN, Discord 웹훅)는 비밀값이라 이 스크립트가 만들지 않습니다. 없으면 템플릿만 복사하고 멈춥니다.
# 클라우드 보안 목록(오라클 VCN Security List)에서 80·443·22를 여는 것은 콘솔에서 따로(DEPLOY.md).
set -euo pipefail
cd "$(dirname "$0")/.."
COMPOSE="docker compose -f docker-compose.prod.yml"
VOLUME=${VOLUME:-market-redis-data}

echo "== 1) 스왑"
if ! swapon --show | grep -q /swapfile; then
  sudo fallocate -l 2G /swapfile && sudo chmod 600 /swapfile && sudo mkswap /swapfile >/dev/null && sudo swapon /swapfile
  grep -q '^/swapfile' /etc/fstab || echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab >/dev/null
fi

echo "== 2) Docker"
if ! command -v docker >/dev/null; then
  curl -fsSL https://get.docker.com -o /tmp/get-docker.sh && sudo sh /tmp/get-docker.sh >/tmp/docker-install.log 2>&1
  sudo usermod -aG docker "$USER"
fi

echo "== 3) 방화벽 80·443"
for port in 80 443; do
  if ! sudo iptables -C INPUT -p tcp --dport "$port" -m state --state NEW -j ACCEPT 2>/dev/null; then
    line=$(sudo iptables -L INPUT --line-numbers -n | awk '/REJECT/ {print $1; exit}')
    if [ -n "$line" ]; then sudo iptables -I INPUT "$line" -p tcp --dport "$port" -m state --state NEW -j ACCEPT
    else sudo iptables -A INPUT -p tcp --dport "$port" -m state --state NEW -j ACCEPT; fi
  fi
done
sudo netfilter-persistent save >/dev/null 2>&1 || true

echo "== 4) .env"
if [ ! -f .env ]; then
  (umask 077 && cp .env.example .env)
  echo "  .env를 템플릿에서 만들었습니다. nano .env 로 토스·AI 키, SIGNUP_INVITE_CODE, SITE_DOMAIN, ALLOWED_HOSTS를 넣고 다시 실행하세요."
  exit 1
fi
chmod 600 .env

if [ -n "${RESTORE:-}" ]; then
  echo "== 5) 백업 복원: $RESTORE"
  [ -f "$RESTORE" ] || { echo "  백업 파일이 없습니다: $RESTORE"; exit 1; }
  sudo docker rm -f market-redis market-redis-restore >/dev/null 2>&1 || true
  sudo docker volume create "$VOLUME" >/dev/null
  # 볼륨을 비우고 백업 파일을 dump.rdb로 넣은 뒤, AOF를 끈 채로 띄워 읽어 들이고, AOF를 켜서 새로 쓴 다음 저장하고 끝냄
  sudo docker run --rm -v "$VOLUME":/data -v "$(realpath "$RESTORE")":/backup.rdb:ro alpine sh -c 'rm -rf /data/* && cp /backup.rdb /data/dump.rdb'
  sudo docker run -d --name market-redis-restore -v "$VOLUME":/data redis:7-alpine redis-server --appendonly no >/dev/null
  for _ in $(seq 1 30); do sudo docker exec market-redis-restore redis-cli PING 2>/dev/null | grep -q PONG && break; sleep 1; done
  echo "  읽어 들인 키: $(sudo docker exec market-redis-restore redis-cli DBSIZE)"
  sudo docker exec market-redis-restore redis-cli CONFIG SET appendonly yes >/dev/null
  for _ in $(seq 1 60); do
    sudo docker exec market-redis-restore redis-cli INFO persistence | grep -q 'aof_rewrite_in_progress:0' && \
      sudo docker exec market-redis-restore redis-cli INFO persistence | grep -q 'aof_enabled:1' && break
    sleep 1
  done
  sudo docker exec market-redis-restore redis-cli SAVE >/dev/null
  sudo docker rm -f market-redis-restore >/dev/null
fi

echo "== 6) 실행"
sudo $COMPOSE up -d --build

echo "== 7) 매일 백업(05:30 KST)"
sudo cp deploy/backup-redis.sh /usr/local/bin/market-backup-redis
sudo chmod 755 /usr/local/bin/market-backup-redis
echo '30 20 * * * root /usr/local/bin/market-backup-redis >/dev/null 2>&1' | sudo tee /etc/cron.d/market-backup >/dev/null
sudo chmod 644 /etc/cron.d/market-backup

sleep 20
sudo $COMPOSE ps --format '{{.Name}} {{.Status}}'
echo "완료. 브라우저에서 https://<SITE_DOMAIN>/market-trend 로 확인하세요."

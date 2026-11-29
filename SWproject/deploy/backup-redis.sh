#!/bin/bash
# Redis 매일 백업(운영 서버, cron으로 실행). 회원·가상 포트폴리오·자동 운용 장부·종목 판단 기록이 들어 있습니다.
# 설치: sudo cp deploy/backup-redis.sh /usr/local/bin/market-backup-redis && sudo chmod 755 /usr/local/bin/market-backup-redis
#       echo '30 20 * * * root /usr/local/bin/market-backup-redis' | sudo tee /etc/cron.d/market-backup   # 매일 05:30 KST(20:30 UTC)
# 되돌리기: docker compose down(볼륨은 그대로) → docker cp <백업>.rdb market-redis:/data/dump.rdb → appendonly 끄고 시작해 불러온 뒤 다시 켜기(DEPLOY.md)
set -euo pipefail
DIR=/home/ubuntu/backups/redis
KEEP_DAYS=14
mkdir -p "$DIR"
chmod 700 "$DIR"   # 암호화된 토스 키·비밀번호 해시가 들어 있어 본인만
before=$(docker exec market-redis redis-cli LASTSAVE)
docker exec market-redis redis-cli BGSAVE >/dev/null
for _ in $(seq 1 60); do   # 백그라운드 저장이 끝날 때까지(최대 60초)
  sleep 1
  [ "$(docker exec market-redis redis-cli LASTSAVE)" != "$before" ] && break
done
stamp=$(TZ=Asia/Seoul date +%F)
docker cp market-redis:/data/dump.rdb "$DIR/redis-$stamp.rdb"
chmod 600 "$DIR/redis-$stamp.rdb"
find "$DIR" -name 'redis-*.rdb' -mtime +"$KEEP_DAYS" -delete
echo "$(date -Is) backup ok $(du -h "$DIR/redis-$stamp.rdb" | cut -f1)" >> "$DIR/backup.log"

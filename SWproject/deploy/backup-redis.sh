#!/bin/bash
# Redis 매일 백업(운영 서버, cron으로 실행). 회원·가상 포트폴리오·자동 운용 장부·종목 판단 기록이 들어 있습니다.
# 설치: deploy/install.sh가 함께 설치(직접: sudo cp deploy/backup-redis.sh /usr/local/bin/market-backup-redis
#       && echo '30 20 * * * root /usr/local/bin/market-backup-redis >/dev/null 2>&1' | sudo tee /etc/cron.d/market-backup)
# 서버 밖 사본: PC에서 deploy/pull-backup.ps1이 매일 최신 파일을 내려받음(그래서 파일 주인은 ubuntu, 권한 600).
# 되돌리기: RESTORE=<백업.rdb> bash deploy/install.sh (DEPLOY.md)
set -euo pipefail
DIR=/home/ubuntu/backups/redis
KEEP_DAYS=14
OWNER=ubuntu
mkdir -p "$DIR"
chown "$OWNER:$OWNER" "$DIR" /home/ubuntu/backups
chmod 700 "$DIR"   # 암호화된 토스 키·비밀번호 해시가 들어 있어 본인만
before=$(docker exec market-redis redis-cli LASTSAVE)
docker exec market-redis redis-cli BGSAVE >/dev/null
for _ in $(seq 1 60); do   # 백그라운드 저장이 끝날 때까지(최대 60초)
  sleep 1
  [ "$(docker exec market-redis redis-cli LASTSAVE)" != "$before" ] && break
done
stamp=$(TZ=Asia/Seoul date +%F)
docker cp market-redis:/data/dump.rdb "$DIR/redis-$stamp.rdb"
chown "$OWNER:$OWNER" "$DIR/redis-$stamp.rdb"
chmod 600 "$DIR/redis-$stamp.rdb"
find "$DIR" -name 'redis-*.rdb' -mtime +"$KEEP_DAYS" -delete
# 매일 판단 재료 기록(볼륨 market-archive) 전체를 하나로 묶어 둠(작아서 통째로; 볼륨이 없으면 건너뜀)
if docker volume inspect market-archive >/dev/null 2>&1; then
  docker run --rm -v market-archive:/a:ro -v "$DIR":/b alpine sh -c "tar czf /b/archive-$stamp.tgz -C /a . && chown $(id -u "$OWNER"):$(id -g "$OWNER") /b/archive-$stamp.tgz && chmod 600 /b/archive-$stamp.tgz"
  find "$DIR" -name 'archive-*.tgz' -mtime +"$KEEP_DAYS" -delete
fi
echo "$(date -Is) backup ok $(du -h "$DIR/redis-$stamp.rdb" | cut -f1)" >> "$DIR/backup.log"
chown "$OWNER:$OWNER" "$DIR/backup.log"

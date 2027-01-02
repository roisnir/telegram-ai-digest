#!/usr/bin/env bash
# One digest run, from cron. Installed to /opt/telegram-news-digest/run.sh by deploy/deploy.sh:
# edit it in the repo, not there. The argument is the image tag (default: prod).
TAG=${1:-prod}
# A deploy may be editing the published pages. Wait for it, but never skip a digest over it.
exec 9> "$HOME/.telegram-ai-digest/run.lock"
flock -w 600 9 || echo "run.sh: deploy lock still held after 10 minutes, running anyway" >> /var/log/digest.log
echo "########## running telegram ai digest $TAG ##########" >> /var/log/digest.log
docker run --rm \
  -e DIGEST_IMAGE_HASH="$(docker image inspect "telegram-ai-digest:$TAG" --format '{{.Id}}')" \
  -v /opt/telegram-news-digest/.env:/app/.env:ro \
  -v /opt/telegram-news-digest/session.session:/app/session.session \
  -v /opt/nginx/digest:/var/www/digest \
  -v /opt/telegram-news-digest/wa-auth:/app/scripts/wa/auth \
  "telegram-ai-digest:$TAG" >> /var/log/digest.log 2>&1

# Point latest.html at the newest digest — nginx serves it at news.252.co.il/
ln -sfn "$(ls -1 /opt/nginx/digest/digest-*.html | sort | tail -n1 | xargs -n1 basename)" \
        /opt/nginx/digest/latest.html

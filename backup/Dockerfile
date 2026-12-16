# Nightly backups of dry-dock's state to brew-bucket's `backups` bucket
# (90-day retention, a bucket setting — this never deletes anything).
FROM alpine:3.20
RUN apk add --no-cache postgresql16-client git curl
COPY backup.sh /usr/local/bin/backup.sh
RUN chmod +x /usr/local/bin/backup.sh
CMD ["/usr/local/bin/backup.sh"]

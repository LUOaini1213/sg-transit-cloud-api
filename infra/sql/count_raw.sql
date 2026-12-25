SELECT count(*) AS total, count(DISTINCT CASE WHEN valid THEN snapshot || '/' || link_id END) AS accepted
FROM (__CHECKED__)

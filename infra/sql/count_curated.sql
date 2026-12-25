SELECT count(*) AS stored, count(DISTINCT snapshot || '/' || link_id) AS links
FROM speeds WHERE snapshot IN (__SNAPSHOTS__)

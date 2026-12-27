SELECT snapshot, category, count(*) AS links, round(avg(CAST(band AS double)), 3) AS mean_band,
  round(CAST(count_if(band <= 2) AS double) / count(*), 4) AS share_below_20kmh
FROM speeds WHERE snapshot IN (__SNAPSHOTS__) GROUP BY snapshot, category ORDER BY snapshot, category

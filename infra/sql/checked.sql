SELECT snapshot, trim(r.linkid) AS link_id, trim(r.roadname) AS road, trim(r.roadcategory) AS category,
  try_cast(r.speedband AS integer) AS band,
  try_cast(r.minimumspeed AS integer) AS min_kmh,
  try_cast(r.maximumspeed AS integer) AS max_kmh,
  coalesce(regexp_like(trim(r.linkid), '^[0-9]{1,12}$')
    AND try_cast(r.speedband AS integer) BETWEEN 1 AND 8
    AND try_cast(r.minimumspeed AS integer) BETWEEN 0 AND try_cast(r.maximumspeed AS integer)
    AND is_finite(try_cast(r.startlat AS double)) AND is_finite(try_cast(r.startlon AS double))
    AND is_finite(try_cast(r.endlat AS double)) AND is_finite(try_cast(r.endlon AS double)), false) AS valid
FROM raw_speed_bands CROSS JOIN UNNEST(value) AS page (r)
WHERE snapshot IN (__SNAPSHOTS__)

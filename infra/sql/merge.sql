MERGE INTO speeds t USING (
  SELECT snapshot, link_id, max_by(road, band) AS road, max_by(category, band) AS category,
    max(band) AS band, max_by(min_kmh, band) AS min_kmh, max_by(max_kmh, band) AS max_kmh
  FROM (__CHECKED__) WHERE valid GROUP BY snapshot, link_id
) s ON t.snapshot = s.snapshot AND t.link_id = s.link_id
WHEN MATCHED AND (t.band <> s.band OR t.min_kmh <> s.min_kmh OR t.max_kmh <> s.max_kmh
    OR t.road <> s.road OR t.category <> s.category)
  THEN UPDATE SET road = s.road, category = s.category, band = s.band, min_kmh = s.min_kmh, max_kmh = s.max_kmh
WHEN NOT MATCHED
  THEN INSERT (snapshot, captured_at, link_id, road, category, band, min_kmh, max_kmh)
  VALUES (s.snapshot, CAST(date_parse(s.snapshot, '%Y%m%d_%H%i') AS timestamp(6)), s.link_id, s.road,
    s.category, s.band, s.min_kmh, s.max_kmh)

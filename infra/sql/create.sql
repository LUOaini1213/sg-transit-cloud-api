CREATE TABLE IF NOT EXISTS speeds (
  snapshot string, captured_at timestamp, link_id string, road string,
  category string, band int, min_kmh int, max_kmh int)
PARTITIONED BY (day(captured_at))
LOCATION 's3://__BUCKET__/curated/speeds/'
TBLPROPERTIES ('table_type'='ICEBERG', 'format'='parquet')

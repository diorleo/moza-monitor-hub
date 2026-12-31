"""Read-time MSRP evaluation; the original observation and task are immutable."""
if __package__:
    from .crawl_engine import _calc_status
else:
    from crawl_engine import _calc_status

def prepare_current_prices(conn):
    settings = dict(conn.execute("SELECT key,value FROM settings").fetchall())
    thresholds = tuple(float(settings.get(k,d)) for k,d in (
        ("thresh_low",5),("thresh_high",5),("thresh_critical",20)))
    def diff(price,msrp):
        return round(price-msrp,2) if price is not None and msrp>0 else None
    def pct(price,msrp):
        d=diff(price,msrp)
        return round(d/msrp*100,2) if d is not None else None
    conn.create_function("current_diff",2,diff,deterministic=True)
    conn.create_function("current_pct",2,pct,deterministic=True)
    conn.create_function("current_status",2,lambda price,msrp:_calc_status(pct(price,msrp),*thresholds),deterministic=True)
    # A temporary SQL view keeps ordering, filters, dashboard and export consistent.
    # Do not modify latest observations, their task counts or price_history.
    conn.execute("""CREATE TEMP VIEW current_price_snapshots AS
      SELECT s.id,s.channel_id,s.channel,s.product_code,s.product_name,
        COALESCE(p.msrp,s.msrp) AS msrp,s.listing_price,
        CASE WHEN s.data_source='real' THEN current_diff(s.listing_price,COALESCE(p.msrp,s.msrp)) ELSE s.price_diff END AS price_diff,
        CASE WHEN s.data_source='real' THEN current_pct(s.listing_price,COALESCE(p.msrp,s.msrp)) ELSE s.diff_pct END AS diff_pct,
        CASE WHEN s.data_source='real' AND s.status!='Unauthorized' THEN current_status(s.listing_price,COALESCE(p.msrp,s.msrp)) ELSE s.status END AS status,
        s.product_url,s.crawl_time,s.task_id,s.data_source,
        s.msrp AS observed_msrp,s.status AS observed_status
      FROM price_snapshots s LEFT JOIN products p ON s.product_code=p.code""")

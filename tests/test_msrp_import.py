"""Offline regression coverage, using synthetic SKUs and no private data."""
import sqlite3
import unittest
from decimal import Decimal
from apps.price_monitor.backend.msrp_import import parse_msrp,compare
from apps.price_monitor.backend.current_prices import prepare_current_prices


class MSRPTests(unittest.TestCase):
    def test_thousands_and_quoted_values(self):
        parsed,repaired=parse_msrp('code,name,msrp\nA,Product A,$1,299.00\nB,"B, a name","$2,999.00"\nC,C,99.50')
        self.assertEqual(parsed,{"A":Decimal("1299.00"),"B":Decimal("2999.00"),"C":Decimal("99.50")})
        self.assertEqual(repaired,1)
    def test_reject_ambiguous_malformed_or_duplicate_rows(self):
        for row in ('A,A,1,junk','A,A,2,99.00','A,A,0','A,A,12.45.67','A,A,1\na,B,2'):
            with self.subTest(row=row),self.assertRaises(ValueError):
                parse_msrp('code,name,msrp\n'+row)
    def test_match_only_existing_and_do_not_touch_metadata(self):
        original=[{"code":"A","name":"Original name","catalog":"Racing","status":"Inactive","msrp":10}]
        self.assertEqual(compare(original,{"A":Decimal("20")}),{"A":20.0})
        self.assertEqual(original[0]["msrp"],10)
        with self.assertRaises(ValueError):
            compare(original,{"B":Decimal("30")})
    def test_current_evaluation_does_not_rewrite_observations(self):
        conn=sqlite3.connect(":memory:")
        conn.row_factory=sqlite3.Row
        conn.executescript("""
        CREATE TABLE products(code,msrp);
        INSERT INTO products VALUES('A',100);
        CREATE TABLE settings(key,value);
        INSERT INTO settings VALUES('thresh_low','5'),('thresh_high','5'),('thresh_critical','20');
        CREATE TABLE price_snapshots(id,channel_id,channel,product_code,product_name,msrp,
           listing_price,price_diff,diff_pct,status,product_url,crawl_time,task_id,data_source);
        INSERT INTO price_snapshots VALUES(1,1,'Shop','A','A',200,100,-100,-50,'Critical','url','UTC',1,'real');
        INSERT INTO price_snapshots VALUES(2,2,'Shop2','A','A',200,NULL,NULL,NULL,'Missing','','UTC',1,'unavailable');
        """)
        prepare_current_prices(conn)
        rows=conn.execute('SELECT * FROM current_price_snapshots ORDER BY id').fetchall()
        self.assertEqual((rows[0]['msrp'],rows[0]['observed_msrp'],rows[0]['price_diff'],rows[0]['status']),(100,200,0,"Normal"))
        self.assertEqual((rows[1]['listing_price'],rows[1]['status']),(None,"Missing"))
        self.assertEqual(tuple(conn.execute('SELECT msrp,status FROM price_snapshots WHERE id=1').fetchone()),(200,'Critical'))
        conn.close()

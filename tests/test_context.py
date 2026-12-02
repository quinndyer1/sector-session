import csv
import tempfile
import unittest
from datetime import date, datetime
from decimal import Decimal as D
from pathlib import Path

from sector_session.context import (FP_FIELDS, FootprintBar, Profile, aggregate, evaluate_context,
                                    footprint, load_context, profiles, value_area, with_footprint)
from sector_session.data import parse_bar
from sector_session.strategy import Bar, NY, Signal


class ContextTests(unittest.TestCase):
    def test_poc_ties_and_value_area_ties_go_lower(self):
        self.assertEqual(value_area({(50 + i): v for i, v in enumerate([1,4,7,4,1])}), (51,52,53))
        self.assertEqual(value_area({50:8,51:8,52:4}), (50,50,51))

    def test_aggressor_attribution_and_lower_wick_by_bin(self):
        end = datetime(2024,11,26,10,15,tzinfo=NY)
        prints = [(D("10.10"),20,"buy"),(D("9.99"),130,"sell"),(D("10.12"),40,"buy")]
        r,_ = footprint(prints,"AAA",end,D(".01"))
        basic = parse_bar({k:v for k,v in r.items() if k not in FP_FIELDS})
        bar = with_footprint(basic,r)
        self.assertIsInstance(bar,FootprintBar)
        self.assertEqual((bar.buy_volume,bar.bar_poc,bar.lower_wick_delta,bar.poc_delta), (60,9.99,-130,-130))
        p = Profile("AAA","2024-11-25","2024-11-22","2024-11-25T16:08:00-05:00",10,10.08,10.11,10,
                    gamma=-2e7, gamma_unit="USD_per_1pct",gamma_asof="2024-11-25T16:01:00-05:00")
        sig = Signal("AAA","failed_breakdown",9.98,1.)
        self.assertEqual(evaluate_context(p,[bar]*3,sig)[:2],(True,.5))
        r["poc_delta"]=12
        self.assertFalse(evaluate_context(p,[with_footprint(basic,r)]*3,sig)[0])
        self.assertFalse(evaluate_context(None,[bar]*3,sig)[0])

    def test_causal_profile_assembly_and_split_basis(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            (root/"calendar.csv").write_text("date,close\n2024-11-25,16:00\n2024-11-26,16:00\n2024-11-27,16:00\n")
            for d,price in (("2024-11-25",80),("2024-11-26",40)):
                path=root/"trades.csv"
                path.write_text(f"timestamp,symbol,price,size,side,trade_id\n{d}T10:00:00-05:00,AAA,{price},25,buy,1\n")
                aggregate(root,date.fromisoformat(d),path,".01",d+"T16:01:00-05:00")
                with (root/"bars"/(d+".csv")).open() as f:
                    b=parse_bar(next(csv.DictReader(f)))
                    self.assertEqual((b.end.hour,b.end.minute,b.buy_volume),(10,5,25))
            (root/"splits.csv").write_text("date,symbol,ratio\n2024-11-26,AAA,2\n2024-11-27,AAA,2\n")
            d = date(2024,11,27)
            g=root/"gamma.csv"
            g.write_text("symbol,gamma,gamma_unit,gamma_asof\nAAA,-10,USD_per_1pct,2024-11-27T09:30:00-05:00\n")
            with self.assertRaisesRegex(ValueError,"future profile"):
                profiles(root,d,g)
            profiles(root,d)
            p=load_context(root,d)["AAA"]
            self.assertEqual((p.older_poc,p.poc,p.val,p.vah),(20,20,20,20))

    def test_duplicate_prints_do_not_publish(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);d=date(2024,11,26)
            (root/"calendar.csv").write_text(f"date,close\n{d},16:00\n")
            path=root/"trades.csv"
            path.write_text("timestamp,symbol,price,size,side,trade_id\n"+f"{d}T10:00:00-05:00,AAA,40,10,sell,5\n"*2)
            with self.assertRaisesRegex(ValueError,"duplicate"):
                aggregate(root,d,path,".01",f"{d}T16:00:00-05:00")
            self.assertFalse(list((root/"bars").iterdir()))
            self.assertFalse(list((root/"distributions").iterdir()))


if __name__ == "__main__":
    unittest.main()

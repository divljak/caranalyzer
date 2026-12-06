"""Engine / power / fuel / gearbox parsing from titles and ad-page labels. No network."""
import unittest

from scrapers.vehicle_specs import engine_token, parse_specs, title_specs


class TitleSpecTests(unittest.TestCase):
    def test_vw_family_displacement_and_dsg(self):
        s = title_specs('VW Golf 7 2.0 TDI DSG Highline')
        self.assertEqual((2.0, 'TDI', 'diesel', 'automatic', 'DSG'),
                         (s['engine_liters'], s['engine_family'], s['fuel'], s['gearbox'], s['gearbox_detail']))

    def test_comma_decimal_and_petrol_family(self):
        s = title_specs('Škoda Octavia 1,5 TSI ACT Style')
        self.assertEqual((1.5, 'TSI', 'petrol'), (s['engine_liters'], s['engine_family'], s['fuel']))

    def test_other_families(self):
        cases = {'Peugeot 3008 1.5 BlueHDi EAT8': ('BlueHDi', 'diesel', 'automatic'),
                 'Renault Megane 1.5 dCi': ('dCi', 'diesel', None),
                 'Mercedes C 220 CDI Avantgarde automatik': ('CDI', 'diesel', 'automatic'),
                 'Ford Kuga 2.0 TDCi Titanium': ('TDCi', 'diesel', None),
                 'Audi A4 2.0 TFSI S tronic': ('TFSI', 'petrol', 'automatic'),
                 'Hyundai Tucson 1.6 T-GDI': ('T-GDI', 'petrol', None)}
        for title, (family, fuel, gearbox) in cases.items():
            s = title_specs(title)
            self.assertEqual((family, fuel, gearbox), (s['engine_family'], s['fuel'], s['gearbox']), title)

    def test_power_in_kw_or_hp(self):
        self.assertEqual(110, title_specs('Golf 2.0 TDI 110 kW')['power_kw'])
        self.assertEqual(150, title_specs('Passat 2.0 TDI 150 KS')['power_hp'])

    def test_bmw_diesel_suffix_does_not_invent_displacement(self):
        s = title_specs('BMW 320d xDrive M paket')
        self.assertEqual(('diesel', None), (s['fuel'], s['engine_liters']))

    def test_manual_and_plain_words(self):
        s = title_specs('Opel Astra 1.6 dizel manuelni mjenjač')
        self.assertEqual(('diesel', 'manual'), (s['fuel'], s['gearbox']))

    def test_numbers_that_are_not_engines_are_ignored(self):
        s = title_specs('Golf 7 2015 godište 185.000 km')
        self.assertIsNone(s['engine_liters'])
        self.assertIsNone(s['power_kw'])
        s = title_specs('Polo 9.5 hiljada')  # 9.5 is out of the engine range
        self.assertIsNone(s['engine_liters'])

    def test_empty_title(self):
        s = title_specs(None)
        self.assertTrue(all(v is None for v in s.values()))


class MergedSpecTests(unittest.TestCase):
    def test_detail_labels_win_and_title_adds_family(self):
        s = parse_specs('VW Golf 7 1.6 TDI', {'Kubikaža': '2.0', 'Snaga motora (KW)': '110', 'Gorivo': 'Dizel',
                                              'Transmisija': 'Automatik'})
        self.assertEqual((2.0, 'TDI', 110, 150, 'diesel', 'automatic', '2.0 TDI', 'detail+title'),
                         (s['engine_liters'], s['engine_family'], s['power_kw'], s['power_hp'], s['fuel'],
                          s['gearbox'], s['engine_token'], s['source']))

    def test_ccm_label_and_contradicting_family(self):
        s = parse_specs('Golf TDI', {'Kubikaža': '1395', 'Gorivo': 'Benzin'})
        self.assertEqual((1.4, None, 'petrol', '1.4 benzin'),
                         (s['engine_liters'], s['engine_family'], s['fuel'], s['engine_token']))

    def test_hp_only_title_fills_kw(self):
        s = parse_specs('Audi A4 2.0 TDI 150 KS', None)
        self.assertEqual((110, 150, 'title'), (s['power_kw'], s['power_hp'], s['source']))

    def test_nothing_known(self):
        s = parse_specs('Prodajem auto', {})
        self.assertIsNone(s['source'])
        self.assertIsNone(s['engine_token'])

    def test_engine_token_forms(self):
        self.assertEqual('1.6 TDI', engine_token(1.6, 'TDI', 'diesel'))
        self.assertEqual('1.6 dizel', engine_token(1.6, None, 'diesel'))
        self.assertEqual('TDI', engine_token(None, 'TDI', 'diesel'))
        self.assertIsNone(engine_token(None, None, 'diesel'))


if __name__ == '__main__':
    unittest.main()

import unittest

from jobscout.core import parse_salary, parse_salary_text

ZONES = "New York City: $200,000 - $250,000\nColorado: $170,000 - $210,000\nTexas: $150,000 - $180,000"


class SalaryText(unittest.TestCase):
    def check(self, cases):
        for text, expected in cases.items():
            with self.subTest(text=text):
                self.assertEqual(parse_salary_text(text), expected)

    def test_not_salaries(self):
        self.check(dict.fromkeys([
            "", None, "$100 - $200 stipend", "a $100 - $200 monthly stipend", "raised $200 to $400 million",
            "raised $1.2 - $1.5M", "own $25–30M in new ARR", "manage a budget of $500K - $900K",
            "$500K - $900K quota", "Pay Range $20 - $45 USD", "$8,000 - $10,000 per month",
            "$150,000 - $180,000 CAD", "CA$150,000 - $180,000", "a sign-on bonus of $20,000 - $30,000",
        ], (None, None)))

    def test_ranges(self):
        self.check({
            "$230 - $275K": (230_000, 275_000),
            "$230K - $275": (230_000, 275_000),
            "$230k–$275k": (230_000, 275_000),
            "$140,000-$170,000/yr": (140_000, 170_000),
            "$95,000.00 USD to $115,000.00 USD annually": (95_000, 115_000),
            "$185,000. USD - $235,000. USD.": (185_000, 235_000),
            "184,000 USD - 287,500 USD": (184_000, 287_500),
            "US$120,000 - US$140,000": (120_000, 140_000),
            "$150K - $180K plus bonus": (150_000, 180_000),
        })

    def test_hourly_needs_wording(self):
        self.check({
            "$45 - $60 per hour": (93_600, 124_800),
            "$45-$60/hr": (93_600, 124_800),
            "Hourly rate: $45 - $60": (93_600, 124_800),
            "Pay for hourly teammates\n$45—$60 USD": (93_600, 124_800),
            "$45 - $60": (None, None),
        })

    def test_single_salary(self):
        self.check({
            "The annual salary is $210,000.": (210_000, 210_000),
            "Salary: $95,000/year": (95_000, 95_000),
            "$130,000 per year": (130_000, 130_000),
            "starting salary is $90,000": (None, None),  # a floor, not the salary
            "We gave $210,000 to charity": (None, None),
        })


class PayZones(unittest.TestCase):
    def test_uses_the_jobs_own_zone(self):
        self.assertEqual(parse_salary(ZONES, ["Denver, CO"]), (170_000, 210_000, False))
        self.assertEqual(parse_salary(ZONES, ["New York, NY"]), (200_000, 250_000, False))

    def test_highest_when_unclear(self):
        self.assertEqual(parse_salary(ZONES, ["Remote - US"]), (200_000, 250_000, True))
        self.assertEqual(parse_salary(ZONES, ["Denver, CO", "Austin, TX"]), (170_000, 210_000, True))

    def test_label_after_the_range(self):
        text = "$200K-$250K (San Francisco), $180K-$220K (Austin)"
        self.assertEqual(parse_salary(text, ["Austin, TX"]), (180_000, 220_000, False))

    def test_outside_a_place_is_not_that_place(self):
        text = "Outside of New York: $150,000 - $180,000\nNew York: $200,000 - $240,000"
        self.assertEqual(parse_salary(text, ["New York, NY"]), (200_000, 240_000, False))

    def test_repeated_range_is_one_range(self):
        self.assertEqual(parse_salary("$100K-$120K. Again: $100,000 - $120,000"), (100_000, 120_000, False))

    def test_base_pay_beats_on_target_earnings(self):
        for text in ("OTE $300K-$350K, base $150K-$180K", "$150K-$180K base, $300K-$350K OTE"):
            self.assertEqual(parse_salary(text), (150_000, 180_000, False))


if __name__ == "__main__":
    unittest.main()

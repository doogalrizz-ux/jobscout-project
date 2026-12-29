import unittest

from jobscout.core import classify_location, clearly_non_us
from jobscout.personal import Filters

US, US_REMOTE, ABROAD = (True, False), (True, True), (False, False)


class ClassifyLocation(unittest.TestCase):
    def test_locations(self):
        for locations, expected in [
            (["Austin, TX"], US), (["US-TX-Austin"], US), (["Woodbridge NJ 07095"], US), (["Tulsa OK"], US),
            (["Dublin, OH"], US), (["New Mexico"], US), (["Boston, MA; Vancouver, Canada"], US),
            (["London & San Francisco"], US),
            (["Remote"], US_REMOTE), (["Remote - US"], US_REMOTE), (["United States"], US_REMOTE),
            (["Berlin, DE"], ABROAD), (["Toronto, ON, Canada"], ABROAD), (["Dublin, Ireland"], ABROAD),
            (["Remote - Canada"], ABROAD), (["Remote (IND)"], ABROAD), (["Mexico City, Mexico"], ABROAD),
        ]:
            with self.subTest(locations=locations):
                self.assertEqual(classify_location(locations), expected)

    def test_remote_flag(self):
        self.assertEqual(classify_location(["Austin, TX"], remote_flag=True), US_REMOTE)
        self.assertEqual(classify_location(["London"], remote_flag=True), ABROAD)

    def test_unrecognized_place_is_not_clearly_abroad(self):
        self.assertFalse(clearly_non_us("Main Campus"))
        self.assertTrue(clearly_non_us("Paris, France"))


class PersonalLocation(unittest.TestCase):
    def setUp(self):
        self.filters = Filters({"roles": {"include": ["x"], "exclude": []}, "seniority": {"levels": []},
                                "location": {"local": ["brooklyn", "aurora"], "local_label": "Local",
                                             "local_states": ["NY"], "remote": True},
                                "salary": {"min_max_salary": 0}})

    def label(self, location, remote=False, work=""):
        return self.filters.location({"location": location, "remote": remote, "work": work})

    def test_local_and_remote(self):
        self.assertEqual(self.label("Brooklyn, NY", work="Hybrid"), "Local · Hybrid")
        self.assertEqual(self.label("Denver, CO", remote=True), "Remote (US)")
        self.assertIsNone(self.label("Denver, CO"))

    def test_same_name_in_another_state(self):
        self.assertIsNone(self.label("Brooklyn Park, MN 55445"))
        self.assertIsNone(self.label("Aurora, Colorado"))


if __name__ == "__main__":
    unittest.main()

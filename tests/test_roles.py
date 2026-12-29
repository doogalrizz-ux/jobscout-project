"""The page's "AI & Automation" role filter, read straight from web/index.html."""

import json
import re
import unittest
from pathlib import Path

PAGE = (Path(__file__).parent.parent / "web" / "index.html").read_text(encoding="utf-8")
PATTERNS = json.loads(re.search(r'"AI & Automation": (\[.*?"\]),\n', PAGE, re.S).group(1))
ROLE = re.compile("|".join(PATTERNS), re.I)


class AiAutomationFilter(unittest.TestCase):
    def test_matches(self):
        for title in ["Forward Deployed Engineer", "Forward-Deployed AI Accelerator (FDA)", "Senior FDE, Digital",
                      "Senior AI Engineer", "Agentic Workflow Builder, Claims", "GenAI Developer", "AI/ML Engineer",
                      "Applied AI Architect, Enterprise", "AI Solutions Analyst", "AI Operator Lead",
                      "AI deployment engineer (West)", "Director, AI Adoption", "GTM Engineer, Payments",
                      "Go-to-Market Engineer", "Junior AI Automation Engineer", "Business Process Automation Lead",
                      "Workflow Automation Specialist", "Legal Engineer (Automation & AI)", "RPA Developer",
                      "Software Engineer, AI Agents", "Senior Software Engineer, AI", "Agentic Platform Architect"]:
            with self.subTest(title=title):
                self.assertTrue(ROLE.search(title))

    def test_false_matches(self):
        for title in ["Automation Engineer (Delta V)", "QA Automation Engineer", "Test Automation Intern",
                      "Senior Industrial Automation & Controls Engineer", "Marketing Automation Specialist",
                      "AI Electrical Engineer", "AI Support Engineer, Ads", "AI Sales Engineer", "Forward-Deployed Attorney",
                      "Commercial Counsel, Forward Deployed Engineering (FDE)", "Software Engineer", "Insurance Agent",
                      "AI-Enabled Full-Stack Engineer", "Software Engineer, Physics (AI Task Creation)",
                      "Maintenance Engineer", "Software Engineer, Electronic Design Automation (AI Task Creation)"]:
            with self.subTest(title=title):
                self.assertFalse(ROLE.search(title))


if __name__ == "__main__":
    unittest.main()

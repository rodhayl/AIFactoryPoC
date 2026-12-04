import unittest
from duration import minutes

class Duration(unittest.TestCase):
    def test_whole_minutes(self):
        self.assertEqual([minutes(s) for s in (0, 59, 60, 119, 120)], [0, 0, 1, 1, 2])

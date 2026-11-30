import unittest

from bounds import d_cs, d_p2p


class BoundsTests(unittest.TestCase):
    def test_plan_values(self):
        ns = (2, 4, 8, 16)
        expected_cs = (41.94, 83.89, 167.77, 335.54)
        expected_p2p = (27.96, 41.94, 55.92, 67.11)
        for n, expected in zip(ns, expected_cs):
            self.assertAlmostEqual(d_cs(n), expected, places=2)
        for n, expected in zip(ns, expected_p2p):
            self.assertAlmostEqual(d_p2p(n), expected, places=2)


if __name__ == "__main__":
    unittest.main()

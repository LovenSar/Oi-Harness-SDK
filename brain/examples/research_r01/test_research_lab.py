"""Tests for R01 analytical constructions; not end-to-end agent tests."""
import math
import unittest
import research_lab as lab

class InformationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.rows = {r['encoding']: r for r in lab.finite_information()['rows']}
    def test_one_component_does_not_identify_xor(self):
        self.assertEqual(self.rows['x_only']['best_accuracy_xor'], 0.5)
        self.assertEqual(self.rows['z_only']['best_accuracy_xor'], 0.5)
    def test_joint_state_answers_all_queries(self):
        for q in ('xor', 'x', 'z'):
            self.assertEqual(self.rows['joint_x_z'][f'best_accuracy_{q}'], 1.0)
    def test_query_specific_compression_has_a_cost(self):
        self.assertEqual(self.rows['xor_only']['best_accuracy_xor'], 1.0)
        self.assertEqual(self.rows['xor_only']['best_accuracy_x'], 0.5)
        self.assertEqual(self.rows['xor_only']['best_accuracy_z'], 0.5)
    def test_no_memory_has_chance_accuracy(self):
        for q in ('xor', 'x', 'z'):
            self.assertEqual(self.rows['nothing'][f'best_accuracy_{q}'], 0.5)

class ProtocolTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.data = lab.enumerate_protocols()
        cls.rows = {r['policy']: r for r in cls.data['rows']}
    def test_enumeration_count(self):
        self.assertEqual(self.data['total_schedules'], math.factorial(7)//math.factorial(3))
    def test_same_workload_for_every_policy(self):
        self.assertEqual({r['schedules'] for r in self.rows.values()}, {840})
        self.assertEqual({r['version_and_authorization_valid_at_commit'] for r in self.rows.values()}, {84})
    def test_naive_has_invalid_acceptances(self):
        self.assertGreater(self.rows['unchecked']['bad_acceptance'], 0)
    def test_split_check_has_toctou(self):
        row = self.rows['check_then_commit']
        self.assertGreater(row['bad_acceptance'], 0)
        order = ('read','check','change_code','commit','change_schema','change_unrelated','revoke')
        self.assertTrue(lab.evaluate_schedule(order,'check_then_commit')['bad_acceptance'])
    def test_global_atomic_is_safe_but_overconservative(self):
        row = self.rows['atomic_global_version']
        self.assertEqual(row['bad_acceptance'], 0)
        self.assertGreater(row['unnecessary_rejection'], 0)
    def test_full_dependencies_safe_on_enumerated_model(self):
        row = self.rows['atomic_declared_dependencies']
        self.assertEqual(row['bad_acceptance'], 0)
        self.assertEqual(row['unnecessary_rejection'], 0)
        self.assertEqual(row['accepted_valid'], 84)
    def test_hidden_dependency_breaks_guarantee(self):
        self.assertGreater(self.rows['atomic_missing_schema_dependency']['bad_acceptance'], 0)
    def test_authorization_is_independent(self):
        self.assertGreater(self.rows['atomic_dependencies_without_authorization']['bad_acceptance'], 0)
    def test_malformed_inputs_rejected(self):
        with self.assertRaises(ValueError):
            lab.evaluate_schedule(tuple(lab.EVENTS), 'unknown')
        with self.assertRaises(ValueError):
            lab.evaluate_schedule(('read','commit','check'), 'unchecked')

class FreshnessTests(unittest.TestCase):
    def test_no_changes_monotonically_improves(self):
        p = [lab.useful_probability(t,0.08,0.0) for t in (0,1,10,20,80)]
        self.assertEqual(p, sorted(p))
    def test_stationary_point_matches_global_grid_max(self):
        k, lam = 0.08, 0.02
        tstar = math.log1p(k/lam)/k
        peak = lab.useful_probability(tstar,k,lam)
        for i in range(10001):
            self.assertLessEqual(lab.useful_probability(i/100,k,lam), peak + 1e-12)
    def test_past_peak_can_worsen_usable_probability(self):
        self.assertGreater(lab.useful_probability(20,0.08,0.02), lab.useful_probability(80,0.08,0.02))
    def test_invalid_parameters_rejected(self):
        for args in ((-1,0.08,0.02),(1,0,0.02),(1,0.08,-0.1)):
            with self.assertRaises(ValueError):
                lab.useful_probability(*args)

if __name__ == '__main__':
    unittest.main()

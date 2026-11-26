from pathlib import Path
import unittest


class SolveOneRuntimeModeTests(unittest.TestCase):
    def test_runtime_mode_is_forwarded_with_image_default(self):
        script = (Path(__file__).resolve().parents[1] / "solve_one.sh").read_text(
            encoding="utf-8")

        self.assertIn('-e CHAMPION_RUNTIME="${CHAMPION_RUNTIME:-core}" \\', script)

    def test_gateway_execution_id_is_forwarded_into_solver_container(self):
        script = (Path(__file__).resolve().parents[1] / "solve_one.sh").read_text(
            encoding="utf-8")

        self.assertIn('-e CHAMPION_EXECUTION_ID="${CORTEX_JOB_ID:-}" \\', script)


if __name__ == "__main__":
    unittest.main()

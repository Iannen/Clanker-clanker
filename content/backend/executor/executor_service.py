from backend.stdlib import dataclass
import subprocess
from backend.core import engine_deps as d


@dataclass
class ExecutorServiceImpl(d.ExecutorService):
    def execute(self, res: d.IngestApplyResult) -> d.IngestApplyResult:
        for node in getattr(res, 'run_tests', []):
            if not getattr(node, 'test_cmd', None):
                node.executed = True
                node.test_output = "No test command configured."
                continue
            
            try:
                process = subprocess.run(
                    node.test_cmd,
                    shell=True,
                    capture_output=True,
                    text=True
                )
                output = process.stdout
                if process.stderr:
                    output += ("\n" if output else "") + process.stderr
                node.test_output = output
            except Exception as ex:
                node.test_output = f"Failed to run tests: {ex}"
            
            node.executed = True
            
        return res
from pathlib import Path
import subprocess
import tempfile
root = Path(__file__).resolve().parents[1]
with tempfile.TemporaryDirectory() as class_dir:
    subprocess.run(['javac', '--release', '17', '-d', class_dir, str(root / 'implementations/spring-boot/cache-core/src/main/java/de/backendlab/experiments/Experiments.java'), str(root / 'tools/ExtendedChecks.java')], check=True)
    subprocess.run(['java', '-cp', class_dir, 'ExtendedChecks'], check=True)

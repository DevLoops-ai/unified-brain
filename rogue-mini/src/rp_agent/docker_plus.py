"""mini's Docker environment, with two things added: a file can be written
into the container and read from it. Everything else is mini's class."""

import subprocess

from minisweagent.environments.docker import DockerEnvironment


class DockerPlus(DockerEnvironment):
    def read_file(self, path):
        """The text of a file (path from the repository's folder), or None."""
        r = subprocess.run(
            [self.config.executable, "exec", "-w", self.config.cwd,
             self.container_id, "cat", "--", path],
            capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=120)
        return r.stdout if r.returncode == 0 else None

    def write_file(self, path, text):
        """Writes a file (path from the repository's folder); folders are
        made."""
        r = subprocess.run(
            [self.config.executable, "exec", "-i", "-w", self.config.cwd,
             self.container_id, "bash", "-c",
             'mkdir -p "$(dirname "$1")" && cat > "$1"', "bash", path],
            input=text, capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=120)
        if r.returncode != 0:
            raise RuntimeError(f"could not write {path}: {r.stderr.strip()}")

    def has_folder(self, path):
        r = subprocess.run(
            [self.config.executable, "exec", self.container_id, "test", "-d", path],
            capture_output=True, text=True, timeout=120)
        return r.returncode == 0

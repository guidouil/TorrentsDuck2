"""Small checks for the security-sensitive service bootstrap code."""
import base64
import hashlib
import importlib.util
import io
import ipaddress
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest.mock import patch


def load(name, relative):
    spec = importlib.util.spec_from_file_location(name, Path(__file__).parent / relative)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


ftp = load("ftp_auth", "ftp/auth.py")
qbt = load("qbt_init", "qbittorrent/initialize.py")
guardian = load("ftp_guardian", "ftp/guardian.py")


class Services(unittest.TestCase):
    def test_update_preserves_cache_unless_disk_is_low_and_keeps_failure_status(self):
        source = (Path(__file__).resolve().parents[1] / "scripts/update.sh").read_text()
        for scenario in ["success", "dirty", "staged", "untracked", "locked", "low-disk", "reclaimed-disk", "failed-deploy", "failed-health"]:
            with self.subTest(scenario=scenario), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                executable = root / "bin"
                executable.mkdir()
                (root / ".git").mkdir()
                (root / "scripts").mkdir()
                script = root / "update.sh"
                script.write_text(source.replace("cd /opt/torrentduck", "cd " + shlex.quote(str(root)), 1))
                (root / "scripts/deploy.sh").write_text('#!/bin/sh\necho deploy >> "$CALLS"\nexit "$DEPLOY_EXIT"\n')
                stubs = {
                    "id": '#!/bin/sh\necho 1000\n',
                    "flock": '#!/bin/sh\necho "flock $*" >> "$CALLS"\nif test "$SCENARIO" = locked; then exit 1; fi\n',
                    "git": '''#!/bin/sh
echo "git $*" >> "$CALLS"
case "$*:$SCENARIO" in
  "status --porcelain:dirty") echo ' M tracked';;
  "status --porcelain:staged") echo 'M  tracked';;
  "status --porcelain:untracked") echo '?? fixture';;
esac
''',
                    "sudo": '#!/bin/sh\necho "sudo $*" >> "$CALLS"\nexec "$@"\n',
                    "df": '''#!/bin/sh
echo "df $*" >> "$CALLS"
echo 'Filesystem 1024-blocks Used Available Capacity Mounted on'
available=$DISK_AVAILABLE
if test "$SCENARIO" = reclaimed-disk && test -f "$CACHE_PRUNED"; then available=15242880; fi
echo "fixture 100000000 0 $available 0% /fixture/docker"
''',
                    "docker": '''#!/bin/sh
echo "docker $*" >> "$CALLS"
case "$*" in
  info*) echo /fixture/docker;;
  "builder prune -af --keep-storage 1GB") touch "$CACHE_PRUNED";;
  "compose exec -T web node --input-type=module -")
    cat > "$HEALTH_SCRIPT"
    if test "$SCENARIO" = failed-health; then exit 38; fi
    ;;
esac
''',
                }
                for name, body in stubs.items():
                    (executable / name).write_text(body)
                    (executable / name).chmod(0o700)
                calls = root / "calls"
                environment = {
                    **os.environ, "PATH": str(executable) + ":" + os.environ["PATH"],
                    "CALLS": str(calls), "HEALTH_SCRIPT": str(root / "health.js"), "SCENARIO": scenario,
                    "DISK_AVAILABLE": "15242879" if scenario in ["low-disk", "reclaimed-disk"] else "15242880",
                    "CACHE_PRUNED": str(root / "cache-pruned"),
                    "DEPLOY_EXIT": "37" if scenario == "failed-deploy" else "0",
                }
                result = subprocess.run(["sh", str(script)], env=environment, capture_output=True, text=True)
                commands = calls.read_text().splitlines()
                if scenario in ["dirty", "staged", "untracked", "locked"]:
                    self.assertNotEqual(result.returncode, 0)
                    self.assertFalse(any(command.startswith(("git pull", "sudo", "docker")) for command in commands))
                    if scenario == "locked":
                        self.assertEqual(commands, ["flock -n 9"])
                    continue
                cleanup = "docker image prune -f --filter label=com.docker.compose.project=torrentduck"
                cache_cleanup = "docker builder prune -af --keep-storage 1GB"
                self.assertEqual(commands.count(cleanup), 2)
                self.assertEqual(commands[-1], cleanup)
                disk_check = "df -Pk /fixture/docker"
                if scenario in ["low-disk", "reclaimed-disk"]:
                    self.assertEqual(commands.count(cache_cleanup), 1)
                    self.assertEqual(commands.count(disk_check), 2)
                    self.assertLess(commands.index(disk_check), commands.index(cache_cleanup))
                    self.assertEqual(commands[commands.index(cache_cleanup) + 1], disk_check)
                else:
                    self.assertNotIn(cache_cleanup, commands)
                    self.assertEqual(commands.count(disk_check), 1)
                self.assertFalse(any("volume" in command or "system prune" in command or "backup" in command for command in commands))
                self.assertLess(commands.index("git pull --ff-only"), commands.index("sudo sh -s"))
                self.assertLess(commands.index(cleanup), commands.index("df -Pk /fixture/docker"))
                if scenario == "low-disk":
                    self.assertNotEqual(result.returncode, 0)
                    self.assertNotIn("deploy", commands)
                    continue
                self.assertLess(commands.index("df -Pk /fixture/docker"), commands.index("deploy"))
                nginx = "docker compose up -d --no-deps --force-recreate --wait nginx"
                health = "docker compose exec -T web node --input-type=module -"
                if scenario == "failed-deploy":
                    self.assertEqual(result.returncode, 37)
                    self.assertNotIn(nginx, commands)
                    self.assertNotIn(health, commands)
                else:
                    self.assertEqual(result.returncode, 38 if scenario == "failed-health" else 0, result.stderr)
                    self.assertLess(commands.index("deploy"), commands.index(nginx))
                    self.assertLess(commands.index(nginx), commands.index(health))
                    self.assertIn("process.env.ORIGIN + '/api/health'", (root / "health.js").read_text())
                    self.assertIn("(await response.json()).status === 'ok'", (root / "health.js").read_text())
                    if scenario == "failed-health":
                        self.assertNotIn("Deployment complete", result.stdout)

    def test_deploy_replaces_legacy_torrent_networks_before_starting_services(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for directory in ("bin", "deploy", "scripts"):
                (root / directory).mkdir()
            (root / ".env").write_text("FIXTURE=1\n")
            (root / "deploy/firewall.sh").touch()
            script = root / "scripts/deploy.sh"
            shutil.copyfile(Path(__file__).resolve().parents[1] / "scripts/deploy.sh", script)
            stubs = {
                "id": "#!/bin/sh\necho 0\n",
                "install": "#!/bin/sh\nexit 0\n",
                "systemctl": "#!/bin/sh\nexit 0\n",
                "docker": '''#!/bin/sh
echo "docker $*" >> "$CALLS"
if test "$1 $2" = "network inspect"; then
  for name do :; done
  case "$name" in
    torrentduck_rpc) range=$RPC_RANGE;;
    torrentduck_torrent) range=$TORRENT_RANGE;;
    *) exit 2;;
  esac
  test "$range" != missing || exit 1
  printf '%s\\n' "$range"
fi
''',
            }
            for name, body in stubs.items():
                path = root / "bin" / name
                path.write_text(body)
                path.chmod(0o700)
            calls = root / "calls"
            environment = {**os.environ, "PATH": f"{root / 'bin'}:{os.environ['PATH']}", "CALLS": str(calls)}
            rpc, torrent = "torrentduck_rpc", "torrentduck_torrent"
            for rpc_range, torrent_range, removed in [
                ("missing", "missing", []),
                ("172.30.20.128/25", "172.30.40.128/25", []),
                ("", "", [rpc, torrent]),
                ("172.30.20.128/25", "", [torrent]),
            ]:
                with self.subTest(rpc_range=rpc_range, torrent_range=torrent_range):
                    calls.write_text("")
                    result = subprocess.run(["sh", str(script)], env={
                        **environment, "RPC_RANGE": rpc_range, "TORRENT_RANGE": torrent_range,
                    }, capture_output=True, text=True)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    commands = calls.read_text().splitlines()
                    build = commands.index("docker compose build --pull")
                    startup = next(
                        index for index, command in enumerate(commands)
                        if command.startswith(("docker compose up ", "docker compose run "))
                    )
                    self.assertEqual(commands[startup], "docker compose up -d --wait postgres")
                    inspections = [command for command in commands if command.startswith("docker network inspect ")]
                    self.assertCountEqual([command.split()[-1] for command in inspections], [rpc, torrent])
                    mutations = [
                        command for command in commands
                        if command.startswith(("docker compose stop ", "docker compose rm ", "docker network rm "))
                    ]
                    if removed:
                        self.assertEqual(mutations[:2], ["docker compose stop web qbittorrent", "docker compose rm -f web qbittorrent"])
                        self.assertCountEqual([
                            network for command in mutations[2:]
                            for network in command.removeprefix("docker network rm ").split()
                        ], removed)
                    else:
                        self.assertEqual(mutations, [])
                    self.assertEqual(commands[build + 1:startup], inspections + mutations)

    @unittest.skipUnless(shutil.which("docker"), "Docker CLI unavailable")
    def test_local_compose_is_isolated_and_persistent(self):
        result = subprocess.run(
            ["docker", "compose", "-f", "compose.local.yaml", "config", "--format", "json"],
            cwd=Path(__file__).resolve().parents[1], check=True, capture_output=True, text=True,
        )
        configuration = json.loads(result.stdout)
        self.assertEqual(configuration["name"], "torrentduck-local")
        services = configuration["services"]
        self.assertEqual(set(services), {"volumes", "postgres", "web", "qbittorrent", "studio"})
        self.assertEqual(services["web"]["ports"][0]["host_ip"], "127.0.0.1")
        self.assertEqual(services["web"]["ports"][0]["published"], "5180")
        self.assertEqual(services["web"]["build"]["args"]["ORIGIN"], services["web"]["environment"]["ORIGIN"])
        for service in ["postgres", "qbittorrent", "studio"]:
            self.assertFalse(services[service].get("ports"))
        for service in ["postgres", "qbittorrent"]:
            self.assertTrue(all(configuration["networks"][name]["internal"] for name in services[service]["networks"]))
        self.assertEqual(services["web"]["depends_on"]["postgres"]["condition"], "service_healthy")
        self.assertIn("-h 127.0.0.1", services["postgres"]["healthcheck"]["test"][-1])
        self.assertIn("scripts/migrate-db.ts", services["web"]["command"][-1])
        for service in ["web", "qbittorrent"]:
            downloads = next(mount for mount in services[service]["volumes"] if mount["target"] == "/data/downloads")
            self.assertEqual(downloads["source"], "downloads")
            self.assertFalse(downloads.get("read_only", False))
        self.assertEqual(set(configuration["volumes"]), {"postgres", "downloads", "share", "qbittorrent", "studio", "cache"})
        self.assertIn("/data/studio", services["volumes"]["entrypoint"][-1])
        self.assertIn("/data/cache", services["volumes"]["entrypoint"][-1])
        self.assertEqual(services["studio"]["depends_on"]["web"]["condition"], "service_healthy")

    @unittest.skipUnless(shutil.which("docker"), "Docker CLI unavailable")
    def test_studio_worker_has_bounded_resources_and_private_storage(self):
        root = Path(__file__).resolve().parents[1]
        for options in [["--env-file", ".env.example"], ["-f", "compose.local.yaml"]]:
            with self.subTest(options=options):
                result = subprocess.run(
                    ["docker", "compose", *options, "config", "--format", "json"],
                    cwd=root, check=True, capture_output=True, text=True,
                )
                configuration = json.loads(result.stdout)
                services = configuration["services"]
                cache = next(mount for mount in services["web"]["volumes"] if mount["target"] == "/data/cache")
                self.assertFalse(cache.get("read_only", False))
                self.assertIn("TMDB_READ_ACCESS_TOKEN", services["web"]["environment"])
                for name, service in services.items():
                    if name not in ["web", "volumes"]:
                        self.assertFalse(any(mount["target"] == "/data/cache" for mount in service.get("volumes", [])))
                        self.assertNotIn("TMDB_READ_ACCESS_TOKEN", service.get("environment", {}))
                worker = services["studio"]
                self.assertEqual(worker["build"]["target"], "studio")
                self.assertEqual(worker["cpus"], 1)
                self.assertEqual(int(worker["mem_limit"]), 4 * 1024 ** 3)
                self.assertEqual(worker["user"], "10000:10000")
                self.assertTrue(worker["read_only"])
                self.assertEqual(worker["cap_drop"], ["ALL"])
                self.assertIn("no-new-privileges:true", worker["security_opt"])
                self.assertFalse(worker.get("ports"))
                self.assertEqual(set(worker["networks"]), {"edge", "database"})
                self.assertFalse(configuration["networks"]["edge"].get("internal", False))
                self.assertTrue(configuration["networks"]["database"]["internal"])
                self.assertEqual(set(worker["environment"]), {"DATABASE_URL", "DATA_ROOT", "DOWNLOADS_DIR", "SHARE_DIR", "STUDIO_DIR"})
                for target in ["/data/downloads", "/data/share"]:
                    mount = next(mount for mount in worker["volumes"] if mount["target"] == target)
                    self.assertTrue(mount["read_only"])
                for service in ["web", "studio"]:
                    mount = next(mount for mount in services[service]["volumes"] if mount["target"] == "/data/studio")
                    self.assertFalse(mount.get("read_only", False))
                if "ftp" in services:
                    self.assertFalse(any(mount["target"] == "/data/studio" for mount in services["ftp"]["volumes"]))
                    mount = next(mount for mount in services["nginx"]["volumes"] if mount["target"] == "/data/studio")
                    self.assertTrue(mount["read_only"])
        template = (root / "deploy/nginx/site.conf.template").read_text()
        private_location = template.split("location ^~ /_protected/studio/ {", 1)[1].split("}", 1)[0]
        for protection in ["internal;", "alias /data/studio/;", "disable_symlinks on;", "autoindex off;"]:
            self.assertIn(protection, private_location)

    @unittest.skipUnless(shutil.which("docker"), "Docker CLI unavailable")
    def test_service_cpu_metrics_have_separate_cgroups_and_read_only_access(self):
        result = subprocess.run(
            ["docker", "compose", "--env-file", ".env.example", "config", "--format", "json"],
            cwd=Path(__file__).resolve().parents[1], check=True, capture_output=True, text=True,
        )
        services = json.loads(result.stdout)["services"]
        for service in ["web", "qbittorrent", "postgres", "nginx", "ftp", "studio"]:
            self.assertEqual(services[service]["cgroup_parent"], f"torrentduck-{service}.slice")
        mount = next(mount for mount in services["web"]["volumes"] if mount["target"] == "/host-cgroup")
        self.assertEqual(mount["source"], "/sys/fs/cgroup")
        self.assertTrue(mount["read_only"])
        self.assertNotIn("SYS_ADMIN", services["web"].get("cap_add", []))
        self.assertFalse(services["web"].get("privileged", False))
        self.assertFalse(any("docker.sock" in mount["source"] for mount in services["web"]["volumes"]))

    @unittest.skipUnless(shutil.which("docker"), "Docker CLI unavailable")
    def test_compose_tmpfs_targets_are_absolute(self):
        result = subprocess.run(
            ["docker", "compose", "--env-file", ".env.example", "config", "--format", "json"],
            cwd=Path(__file__).resolve().parents[1], check=True, capture_output=True, text=True,
        )
        for service, configuration in json.loads(result.stdout)["services"].items():
            for mount in configuration.get("tmpfs", []):
                with self.subTest(service=service, mount=mount):
                    self.assertTrue(Path(mount.split(":", 1)[0]).is_absolute())

    @unittest.skipUnless(shutil.which("docker"), "Docker CLI unavailable")
    def test_qbt_static_addresses_are_outside_dynamic_pools(self):
        for options in [[], ["-f", "compose.local.yaml"]]:
            result = subprocess.run(
                ["docker", "compose", "--env-file", ".env.example", *options, "config", "--format", "json"],
                cwd=Path(__file__).resolve().parents[1], check=True, capture_output=True, text=True,
            )
            configuration = json.loads(result.stdout)
            for name, attachment in configuration["services"]["qbittorrent"]["networks"].items():
                with self.subTest(options=options, network=name):
                    config, = configuration["networks"][name]["ipam"]["config"]
                    subnet = ipaddress.ip_network(config["subnet"])
                    dynamic = ipaddress.ip_network(config["ip_range"])
                    address = ipaddress.ip_address(attachment["ipv4_address"])
                    self.assertTrue(dynamic.subnet_of(subnet))
                    self.assertIn(address, subnet)
                    self.assertNotIn(address, dynamic)

    @unittest.skipUnless(shutil.which("docker"), "Docker CLI unavailable")
    def test_qbt_peer_port_matches_published_tcp_and_udp_ports(self):
        for value, expected in [("", "55555"), ("58473", "58473")]:
            with self.subTest(value=value):
                result = subprocess.run(
                    ["docker", "compose", "--env-file", ".env.example", "config", "--format", "json"],
                    cwd=Path(__file__).resolve().parents[1], env={**os.environ, "QBT_PEER_PORT": value},
                    check=True, capture_output=True, text=True,
                )
                qbt_service = json.loads(result.stdout)["services"]["qbittorrent"]
                self.assertEqual(qbt_service["environment"]["QBT_PEER_PORT"], expected)
                self.assertEqual(
                    {(port["protocol"], port["target"], port["published"]) for port in qbt_service["ports"]},
                    {("tcp", int(expected), expected), ("udp", int(expected), expected)},
                )

    def test_firewall_precedes_docker_and_blocks_private_destinations(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            log = root / "calls"
            iptables_stub = f'''#!/bin/sh
printf "%s\\n" "$*" >> "{log}"
case "$*" in
  "-C INPUT -s 172.30.20.2 -j DROP"|"-C INPUT -s 172.30.40.2 -j DROP")
    test ! -e "{root}/old-rule-$4" || exit 1
    touch "{root}/old-rule-$4"
    ;;
  -C*) exit 1;;
esac
'''
            for name, source in {"iptables": iptables_stub, "id": "#!/bin/sh\necho 0\n", "modprobe": "#!/bin/sh\nexit 0\n", "sysctl": "#!/bin/sh\nexit 0\n"}.items():
                (root / name).write_text(source)
                (root / name).chmod(0o700)
            environment = {**os.environ, "PATH": str(root) + ":" + os.environ["PATH"]}
            command = ["sh", str(Path(__file__).resolve().parent / "firewall.sh")]
            subprocess.run(command, env=environment, check=True, capture_output=True)
            calls = log.read_text()
            self.assertTrue(calls.startswith("-N DOCKER-USER\n"))
            for source in ["172.30.20.2", "172.30.40.2"]:
                install = f"-I INPUT 1 -s {source} -m conntrack ! --ctstate ESTABLISHED,RELATED -j DROP"
                remove_legacy = f"-D INPUT -s {source} -j DROP"
                self.assertLess(calls.index(install), calls.index(remove_legacy))
                self.assertNotIn(f"-I INPUT 1 -s {source} -j DROP", calls)
            for private in ["10.0.0.0/8", "127.0.0.0/8", "169.254.0.0/16", "172.16.0.0/12"]:
                self.assertIn("-A DUCK-QBT -d " + private + " -j DROP", calls)
            self.assertLess(calls.index("-A DUCK-QBT -m conntrack --ctstate ESTABLISHED,RELATED"), calls.index("-A DUCK-QBT -d"))
            (root / "iptables").write_text('#!/bin/sh\nexit 1\n')
            failed = subprocess.run(command, env=environment, capture_output=True)
            self.assertNotEqual(failed.returncode, 0)

    def test_certificate_issue_email_and_renewal_only_restart_on_changes(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            executable = root / "bin"
            executable.mkdir()
            certificates = root / "certificates/live/fixture.test"
            certificates.mkdir(parents=True)
            (certificates / "fullchain.pem").write_text("certificate\n")
            (certificates / "privkey.pem").write_text("key\n")
            ftp_tls = root / "ftp-tls"
            ftp_tls.mkdir()
            (ftp_tls / "pure-ftpd.pem").write_text("certificate\nkey\n")
            log = root / "calls"
            configuration = {"services": {"nginx": {"environment": {"DOMAIN": "fixture.test"}}, "certbot": {"environment": {"ACME_EMAIL": "configured@example.org"}, "volumes": [{"source": str(root / "certificates"), "target": "/etc/letsencrypt"}]}}}
            docker_stub = f'''#!/bin/sh
printf "%s\\n" "$*" >> "{log}"
case "$*" in
  *" config "*) cat <<'JSON'
{json.dumps(configuration)}
JSON
    ;;
  *" restart ftp")
    if test -e "{root}/fail-restart"; then
      rm "{root}/fail-restart"
      exit 1
    fi
    ;;
esac
'''
            for name, source in {"docker": docker_stub, "id": "#!/bin/sh\necho 0\n", "openssl": "#!/bin/sh\nexit 0\n"}.items():
                (executable / name).write_text(source)
                (executable / name).chmod(0o700)
            environment = {**os.environ, "PATH": str(executable) + ":" + os.environ["PATH"]}
            environment.pop("ACME_EMAIL", None)
            command = ["sh", str(Path(__file__).resolve().parents[1] / "scripts/deploy-certificates.sh"), "renew"]
            subprocess.run(command, env=environment, check=True, capture_output=True)
            self.assertIn("--profile maintenance config", log.read_text())
            self.assertIn("certbot renew --cert-name fixture.test --no-random-sleep-on-renew --webroot -w /var/www/acme --quiet", log.read_text())
            self.assertNotIn("restart ftp", log.read_text())
            (certificates / "fullchain.pem").write_text("renewed certificate\n")
            (root / "fail-restart").touch()
            failed = subprocess.run(command, env=environment, capture_output=True)
            self.assertNotEqual(failed.returncode, 0)
            self.assertTrue((ftp_tls / ".reload-pending").exists())
            self.assertEqual((ftp_tls / "pure-ftpd.pem").read_text(), "renewed certificate\nkey\n")
            log.write_text("")
            subprocess.run(command, env=environment, check=True, capture_output=True)
            self.assertIn("restart ftp", log.read_text())
            self.assertFalse((ftp_tls / ".reload-pending").exists())
            log.write_text("")
            subprocess.run(command, env=environment, check=True, capture_output=True)
            self.assertNotIn("restart ftp", log.read_text())
            for override, expected in [(None, "configured@example.org"), ("override@example.org", "override@example.org")]:
                with self.subTest(override=override):
                    log.write_text("")
                    issue_environment = environment if override is None else {**environment, "ACME_EMAIL": override}
                    subprocess.run([*command[:-1], "issue"], env=issue_environment, check=True, capture_output=True)
                    self.assertIn("--email " + expected + " -d fixture.test", log.read_text())

    def test_qbt_hash_and_fail_closed(self):
        with tempfile.TemporaryDirectory() as root:
            with self.assertRaises(ValueError):
                qbt.configure(root, "duck", "short", "42420")
            qbt.configure(root, "duck-rpc", "a long production RPC password!", "42420")
            text = (Path(root) / "qBittorrent/qBittorrent.conf").read_text()
            encoded = text.split("@ByteArray(")[1].split(")")[0]
            salt, key = map(base64.b64decode, encoded.split(":"))
            self.assertEqual(key, hashlib.pbkdf2_hmac("sha512", b"a long production RPC password!", salt, 100000, 64))
            self.assertIn("LocalHostAuth=true", text)
            self.assertIn("Session\\Port=42420", text)
            self.assertNotIn("a long production RPC password!", text)

    def test_qbt_peer_port_validation_preserves_existing_config(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "qBittorrent/qBittorrent.conf"
            for port in ["1024", "58473", "65535"]:
                with self.subTest(port=port):
                    qbt.configure(root, "duck-rpc", "a long production RPC password!", port)
                    self.assertIn("Session\\Port=" + port, path.read_text())
            previous = path.read_bytes()
            for port in ["", "0", "1023", "65536", "999999", "abc", "42420/tcp", "42420\n", "042420"]:
                with self.subTest(port=port), self.assertRaises(ValueError):
                    qbt.configure(root, "duck-rpc", "a long production RPC password!", port)
                self.assertEqual(path.read_bytes(), previous)

    def test_qbt_sources_bootstrap_preserves_existing_and_removed_plugins(self):
        sources = Path(__file__).parent / "qbittorrent/search"
        catalogue = json.loads((sources / "catalog.json").read_text())
        self.assertEqual(len({source["id"] for source in catalogue}), len(catalogue))
        for source in catalogue:
            self.assertTrue((sources / (source["id"] + ".py")).is_file())
        with tempfile.TemporaryDirectory() as root:
            engines = Path(root) / "qBittorrent/nova3/engines"
            engines.mkdir(parents=True)
            (engines / "piratebay.py").write_text("existing plugin\n")
            qbt.install_search_sources(root, sources)
            self.assertEqual((engines / "piratebay.py").read_text(), "existing plugin\n")
            self.assertEqual((engines / "nyaasi.py").read_bytes(), (sources / "nyaasi.py").read_bytes())
            self.assertTrue((engines / "torrentscsv.py").is_file())
            self.assertTrue((engines / "limetorrents.py").is_file())
            self.assertFalse((engines / "snowfl.py").exists())
            (engines / "nyaasi.py").unlink()
            qbt.install_search_sources(root, sources)
            self.assertFalse((engines / "nyaasi.py").exists())
            self.assertEqual((engines / "piratebay.py").read_text(), "existing plugin\n")

    def test_bundled_search_plugins_parse_fixture_results(self):
        results = []
        helpers = types.SimpleNamespace(retrieve_url=lambda url: "", htmlentitydecode=lambda value: value)
        printer = types.SimpleNamespace(prettyPrinter=results.append)
        magnet = "magnet:?xt=urn:btih:" + "a" * 40
        with patch.dict(sys.modules, {"helpers": helpers, "novaprinter": printer}):
            piratebay = load("piratebay", "qbittorrent/search/piratebay.py").piratebay()
            piratebay.retrieve_url = lambda url: json.dumps([{
                "id": "42", "name": "Fixture", "info_hash": "a" * 40,
                "size": "1024", "seeders": "2", "leechers": "1", "added": "1",
            }])
            piratebay.search("fixture")
            self.assertTrue(results.pop()["link"].startswith(magnet))

            helpers.retrieve_url = lambda url: json.dumps({"torrents": [{
                "name": "Fixture", "infohash": "a" * 40, "size_bytes": 1024,
                "seeders": 2, "leechers": 1, "created_unix": 1,
            }]})
            load("torrentscsv", "qbittorrent/search/torrentscsv.py").torrentscsv().search("fixture")
            self.assertTrue(results.pop()["link"].startswith(magnet))

            helpers.retrieve_url = lambda url: (
                '<tr><td><a title="Fixture" href="/view/42">Fixture</a></td>'
                f'<td><a href="{magnet}">magnet</a></td><td>1 MiB</td>'
                '<td data-timestamp="1">date</td><td>2</td><td>1</td></tr>'
            )
            load("nyaasi", "qbittorrent/search/nyaasi.py").nyaasi().search("fixture")
            result = results.pop()
            self.assertEqual((result["name"], result["link"], result["seeds"]), ("Fixture", magnet, 2))

            def snowfl_response(url):
                if url == "https://snowfl.com/":
                    return '<script src="b.min.js?fixture"></script>'
                if "b.min.js" in url:
                    return 'findNextItem "fixture-key"'
                return json.dumps([{"name": "Fixture", "magnet": magnet, "size": "1 MiB", "seeder": 2, "leecher": 1}])

            helpers.retrieve_url = snowfl_response
            load("snowfl", "qbittorrent/search/snowfl.py").snowfl().search("fixture")
            result = results.pop()
            self.assertEqual((result["name"], result["link"], result["seeds"]), ("Fixture", magnet, 2))

    def test_limetorrents_emits_only_magnets_with_valid_hashes(self):
        results = []
        helpers = types.SimpleNamespace(retrieve_url=lambda url: "")
        printer = types.SimpleNamespace(prettyPrinter=results.append)
        with patch.dict(sys.modules, {"helpers": helpers, "novaprinter": printer}):
            plugin = load("limetorrents", "qbittorrent/search/limetorrents.py")
            base = "https://itorrents.net/torrent/"
            valid = base + "A" * 40 + ".torrent?title=Fixture"
            for link in [valid, "", base + "a" * 39 + ".torrent", base + "a" * 41 + ".torrent",
                         base + "g" * 40 + ".torrent", "https://untrusted.test/torrent/" + "a" * 40 + ".torrent"]:
                with self.subTest(link=link):
                    results.clear()
                    before = time.time()
                    parser = plugin.limetorrents.MyHtmlParser(plugin.limetorrents.url)
                    parser.feed(
                        '<table class="table2"><tr bgcolor="#F4F4F4"><td>'
                        f'<a href="{link}"></a><a href="/Fixture-torrent-42.html">Fixture</a>'
                        '</td><td>2 days</td><td>1 MB</td><td>2</td><td>1</td></tr></table>'
                    )
                    parser.close()
                    if link != valid:
                        self.assertEqual(results, [])
                        continue
                    self.assertEqual(len(results), 1)
                    result = results[0]
                    self.assertEqual(result["link"], "magnet:?xt=urn:btih:" + "a" * 40)
                    self.assertEqual(result["desc_link"], plugin.limetorrents.url + "/Fixture-torrent-42.html")
                    self.assertEqual((result["name"], result["seeds"], result["leech"]), ("Fixture", "2", "1"))
                    self.assertLess(abs(int(result["pub_date"]) - (before - 2 * 86400)), 2)

    def test_ftp_tls_auth_and_errors(self):
        environment = {"INTERNAL_API_SECRET": "s" * 32, "AUTHD_ACCOUNT": "é space", "AUTHD_PASSWORD": "private", "AUTHD_ENCRYPTED": "1"}

        class Response(io.BytesIO):
            status = 200

        def accept(request, timeout):
            self.assertEqual(json.loads(request.data)["username"], "é space")
            self.assertEqual(request.headers["Authorization"], "Bearer " + "s" * 32)
            return Response(b'{"authorized":true,"role":"member"}')

        self.assertEqual(ftp.authenticate(environment, accept), "member")
        self.assertEqual(ftp.authenticate(environment, lambda *a, **k: Response(b'{"authorized":true,"role":"admin"}')), "admin")
        self.assertFalse(ftp.authenticate(environment, lambda *a, **k: Response(b'{"authorized":true}')))
        self.assertFalse(ftp.authenticate(environment, lambda *a, **k: Response(b'{"authorized":true,"role":"other"}')))
        self.assertFalse(ftp.authenticate({**environment, "AUTHD_ENCRYPTED": "0"}, accept))
        self.assertFalse(ftp.authenticate(environment, lambda *a, **k: Response(b'{"authorized":"true"}')))
        self.assertFalse(ftp.authenticate(environment, lambda *a, **k: Response(b"not-json")))

    def test_ftp_policy_change_and_outage_close_sessions(self):
        class Response(io.BytesIO):
            status = 200

        environment = {"INTERNAL_API_SECRET": "s" * 32}
        current = lambda *a, **k: Response(b'{"revision":"current"}')
        self.assertEqual(guardian.revision(environment, current), "current")
        self.assertTrue(guardian.unchanged("current", environment, current))
        self.assertFalse(guardian.unchanged("old", environment, current))
        self.assertFalse(guardian.unchanged("current", environment, lambda *a, **k: Response(b"invalid")))
        self.assertFalse(guardian.unchanged("current", {}, current))


if __name__ == "__main__":
    unittest.main()

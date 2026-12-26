#!/bin/sh
# Native server prerequisite installer; also used by the Docker node-builder.
set -eu

command -v node >/dev/null 2>&1 || {
  echo 'Install Node.js 22 or 24 (including npm), then rerun this script.' >&2
  exit 1
}
node -e 'const v = Number(process.versions.node.split(".")[0]); if (v < 22) process.exit(1)' || {
  echo 'The compiler indexers require Node.js 22 or newer.' >&2
  exit 1
}
command -v npm >/dev/null 2>&1 || {
  echo 'npm is required to install the compiler indexers.' >&2
  exit 1
}

toolchain_prefix=${LOOM_CODE_TOOLCHAIN_PREFIX:-"$PWD/var/code-toolchains"}
mkdir -p "$toolchain_prefix"
toolchain_prefix=$(cd "$toolchain_prefix" && pwd)
script_dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
packages="$toolchain_prefix/lib/loom-node-tools"
mkdir -p "$packages" "$toolchain_prefix/bin"
cp "$script_dir/code-toolchains/package.json" "$script_dir/code-toolchains/package-lock.json" "$packages/"
npm ci --prefix "$packages" --ignore-scripts --no-fund --no-audit
node "$script_dir/code-toolchains/bind-native.cjs" "$packages" bun pnpm
npm rebuild --prefix "$packages" --ignore-scripts --offline --no-fund --no-audit
for tool in scip-typescript scip-python pnpm pnpx yarn yarnpkg bun bunx; do
  ln -sf "../lib/loom-node-tools/node_modules/.bin/$tool" "$toolchain_prefix/bin/$tool"
done
# Keep both Yarn lockfile formats supported without downloading a tool at
# indexing time or following a repository's executable yarnPath/plugins.
modern="$toolchain_prefix/lib/loom-yarn-modern"
mkdir -p "$modern"
cp "$script_dir/code-toolchains/yarn-modern/package.json" "$script_dir/code-toolchains/yarn-modern/package-lock.json" "$modern/"
npm ci --prefix "$modern" --ignore-scripts --no-fund --no-audit
ln -sf ../lib/loom-yarn-modern/node_modules/.bin/yarn "$toolchain_prefix/bin/yarn-modern"

# The TypeScript tier installs with the bundled pnpm, so check the workspace
# settings, peer dependency selectors and pm-on-fail behavior it relies on.
probe=$(mktemp -d)
trap 'rm -rf "$probe"' EXIT
mkdir -p "$probe/home" "$probe/data" "$probe/cache" "$probe/ws"
shipped_pnpm=$(cd "$probe/home" && HOME="$probe/home" XDG_DATA_HOME="$probe/data" \
  XDG_CACHE_HOME="$probe/cache" "$toolchain_prefix/bin/pnpm" --version) || {
  echo 'The installed pnpm did not report its version.' >&2
  exit 1
}
cat >"$probe/ws/pnpm-workspace.yaml" <<'EOF'
packages: []
lockfile:
  includeResolutionSettings: true
overrides:
  "example:peer": "1.0.0"
EOF
printf '{"name":"probe","private":true,"packageManager":"pnpm@11.10.0"}\n' >"$probe/ws/package.json"
(cd "$probe/ws" && HOME="$probe/home" XDG_DATA_HOME="$probe/data" XDG_CACHE_HOME="$probe/cache" \
  "$toolchain_prefix/bin/pnpm" install --lockfile-only --offline \
  --ignore-scripts --ignore-pnpmfile \
  --pm-on-fail=ignore >/dev/null) || {
  echo 'The installed pnpm cannot load the probe workspace with lockfile options, a peer override, and a pinned packageManager.' >&2
  exit 1
}
flag_pnpm=$(cd "$probe/ws" && HOME="$probe/home" XDG_DATA_HOME="$probe/data" \
  XDG_CACHE_HOME="$probe/cache" "$toolchain_prefix/bin/pnpm" --pm-on-fail=ignore --version) || {
  echo 'The installed pnpm failed with --pm-on-fail=ignore.' >&2
  exit 1
}
env_pnpm=$(cd "$probe/ws" && HOME="$probe/home" XDG_DATA_HOME="$probe/data" \
  XDG_CACHE_HOME="$probe/cache" pnpm_config_pm_on_fail=ignore \
  "$toolchain_prefix/bin/pnpm" --version) || {
  echo 'The installed pnpm failed with pnpm_config_pm_on_fail=ignore.' >&2
  exit 1
}
if [ "$flag_pnpm" != "$shipped_pnpm" ] || [ "$env_pnpm" != "$shipped_pnpm" ]; then
  echo "The installed pnpm ($shipped_pnpm) did not honour pm-on-fail=ignore (flag=$flag_pnpm env=$env_pnpm)." >&2
  exit 1
fi
(cd "$probe/ws" && HOME="$probe/home" XDG_DATA_HOME="$probe/data" XDG_CACHE_HOME="$probe/cache" \
  pnpm_config_pm_on_fail=ignore \
  "$toolchain_prefix/bin/pnpm" ls -r --depth -1 --long --parseable >/dev/null) || {
  echo 'The installed pnpm failed to list the probe workspace with pnpm_config_pm_on_fail=ignore.' >&2
  exit 1
}

printf '\nCompiler indexers installed. Set PATH in the shell that starts Loom:\n'
printf 'export PATH="%s/bin:$PATH"\n' "$toolchain_prefix"

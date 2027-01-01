class ClickhouseLoomLite < Formula
  include Language::Python::Virtualenv

  desc "Local memory server and code index for coding agents"
  homepage "https://github.com/ClickHouse/loom"
  url "https://files.pythonhosted.org/packages/23/aa/f167a9cabea1ac7e4401b8b030c5cae70831b7da6922a6ece1a3ecd8fc43/clickhouse_loom_lite-1.5.0-py3-none-any.whl", using: :nounzip
  sha256 "27bf973f5003812749dad91fdad1c01164bf6d13d4e96a82804328c5aa57339e"
  license all_of: ["Apache-2.0", "Unicode-3.0"]

  depends_on "python@3.13"

  on_macos do
    depends_on arch: :arm64
    depends_on macos: :sonoma
  end

  # The py-rust-stemmers wheel has no room for an absolute library ID.
  preserve_rpath

  def install
    venv = virtualenv_create(libexec, "python3.13", system_site_packages: false)
    system "python3.13", "-m", "pip", "--python", libexec/"bin/python", "install",
           "--only-binary=:all:", "--no-compile", "clickhouse_loom_lite-#{version}-py3-none-any.whl"
    # Homebrew changes the stub library's ID. The Python helpers must still
    # load the copy beside them, even when the wheel links to its build path.
    if OS.mac?
      require "macho"
      (venv.site_packages/"chdb").glob("libpybind11nonlimitedapi_chdb_*.dylib").each do |helper|
        stub = MachO::Tools.dylibs(helper).find do |path|
          path.start_with?("/") && path.end_with?("/libpybind11nonlimitedapi_stubs.dylib")
        end
        next unless stub

        MachO::Tools.change_install_name(helper, stub, "@loader_path/#{File.basename(stub)}")
        MachO.codesign! helper
      end
    end
    bin.install_symlink libexec/"bin/loom", libexec/"bin/clickhouse-loom-lite"
  end

  test do
    require "net/http"

    ENV["LOOM_LLM_PROVIDER"] = "fake"
    ENV["LOOM_EMBEDDING_MODEL"] = "fake-ngram-1024"
    ready = testpath/"ready.json"
    IO.popen([bin/"loom", "lite", "--ephemeral", "--stop-on-stdin-close", "--ready-file", ready], "w") do |lite|
      240.times do
        break if ready.exist? || Process.waitpid(lite.pid, Process::WNOHANG)

        sleep 0.5
      end
      assert_path_exists ready
      url = JSON.parse(ready.read).fetch("url")
      post = lambda do |op, body|
        response = Net::HTTP.post(URI("#{url}/v1/#{op}"), body.to_json, "Content-Type" => "application/json")
        assert_equal "200", response.code, response.body
        JSON.parse(response.body)
      end
      key = { org: "dev", namespace: "local", agent: "brew", memory_key: "greeting" }
      post.call("memory.set", key.merge(value: "Hello from Loom Lite"))
      assert_equal "Hello from Loom Lite", post.call("memory.get", key).fetch("value")
    end
    refute_path_exists ready
  end
end

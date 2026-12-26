{
  lib,
  stdenvNoCC,
  makeWrapper,
  python3,
  tmux,
  rexPackage,
  coreutils,
}:
stdenvNoCC.mkDerivation {
  pname = "tmux-rex-bridge";
  version = "2.1.1";
  src = lib.fileset.toSource {
    root = ../.;
    fileset = lib.fileset.unions [
      ../bridge
      (lib.fileset.fileFilter (file: file.hasExt "py") ../tmux_rex)
      ../rex.zsh
      ../tmux.conf
    ];
  };
  nativeBuildInputs = [makeWrapper];
  dontBuild = true;
  installPhase = ''
    runHook preInstall
    mkdir -p "$out/libexec" "$out/share/tmux-rex-bridge"
    cp -r bridge tmux_rex "$out/libexec/"
    # The store is read-only at runtime. Compile once so each per-window
    # process can start without allocating a compiler for the same modules.
    ${python3}/bin/python3 -Es -m compileall -q --invalidation-mode checked-hash "$out/libexec/tmux_rex"
    install -m644 rex.zsh "$out/share/tmux-rex-bridge/interactive.sh"
    install -m644 tmux.conf "$out/share/tmux-rex-bridge/tmux.conf"
    makeWrapper ${python3}/bin/python3 "$out/bin/tmux-rex-bridge" \
      --add-flags "-EsB $out/libexec/bridge" \
      --set TRB_EXECUTABLE "$out/bin/tmux-rex-bridge" \
      --set TRB_TMUX "${lib.getExe tmux}" \
      --set TRB_REX "${rexPackage}/bin/rex" \
      --suffix PATH : "${lib.makeBinPath [coreutils]}"
    runHook postInstall
  '';
  meta = {
    description = "Live, independently sized tmux windows in Rex";
    mainProgram = "tmux-rex-bridge";
    platforms = ["x86_64-linux" "aarch64-linux" "aarch64-darwin"];
  };
}

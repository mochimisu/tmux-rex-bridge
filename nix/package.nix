{
  lib,
  stdenvNoCC,
  makeWrapper,
  python3,
  tmux,
  rexPackage,
  coreutils,
  secureSocket ? false,
}:
stdenvNoCC.mkDerivation {
  pname = "tmux-rex-bridge";
  version = "2.0.0";
  src = lib.fileset.toSource {
    root = ../.;
    fileset = lib.fileset.unions [../bridge ../tmux_rex ../rex.zsh];
  };
  nativeBuildInputs = [makeWrapper];
  dontBuild = true;
  installPhase = ''
    runHook preInstall
    mkdir -p "$out/libexec" "$out/share/tmux-rex-bridge"
    cp -r bridge tmux_rex "$out/libexec/"
    install -m644 rex.zsh "$out/share/tmux-rex-bridge/interactive.sh"
    makeWrapper ${python3}/bin/python3 "$out/bin/tmux-rex-bridge" \
      --add-flags "-EsB $out/libexec/bridge" \
      --set TRB_EXECUTABLE "$out/bin/tmux-rex-bridge" \
      --set TRB_TMUX "${lib.getExe tmux}" \
      --set TRB_SECURE_SOCKET "${lib.boolToString secureSocket}" \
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

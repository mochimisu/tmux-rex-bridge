{
  runCommand,
  python3,
  tmux,
  zsh,
  bash,
  bridge,
  rexPackage,
}:
runCommand "tmux-rex-bridge-tests" {
  nativeBuildInputs = [(python3.withPackages (ps: [ps.websockets])) tmux zsh bash bridge rexPackage];
} ''
  cp -r ${../.} source
  cd source
  export TRB_TEST_BINARY=${bridge}/bin/tmux-rex-bridge
  python3 -B -m unittest discover -s tests -v
  touch "$out"
''

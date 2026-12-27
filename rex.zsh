# A restored Rex block starts a fresh login shell. Only the daemon decides
# whether the block belongs to this bridge. Leave foreign shells alone.
if [[ $- == *i* && -t 0 && -t 1 && -n ${REX_BLOCK:-} && -z ${TMUX:-} && -z ${ZSH_EXECUTION_STRING:-} && -z ${BASH_EXECUTION_STRING:-} && -z ${TRB_CHECKED:-} ]]; then
  TRB_CHECKED=1
  # Keep the shell PID through exec. Read literal arguments, never shell code.
  if _trb_target=$("${TRB_EXECUTABLE:-tmux-rex-bridge}" shell --prepare "$$"); then
    if [[ -n $_trb_target ]]; then
      _trb_args=()
      {
        IFS= read -r TRB_NATIVE_VIEW
        while IFS= read -r _trb_arg; do
          _trb_args+=("$_trb_arg")
        done
      } <<< "$_trb_target"
      export TRB_NATIVE_VIEW
      exec "${_trb_args[@]}"
    fi
    exit 0
  fi
  unset _trb_target
fi

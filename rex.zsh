# A restored Rex block starts a fresh login shell. Only the daemon decides
# whether the block belongs to this bridge. Fall through on an unavailable daemon.
if [[ $- == *i* && -t 0 && -t 1 && -n ${REX_BLOCK:-} && -z ${TMUX:-} && -z ${ZSH_EXECUTION_STRING:-} && -z ${BASH_EXECUTION_STRING:-} && -z ${TRB_CHECKED:-} ]]; then
  TRB_CHECKED=1
  if "${TRB_EXECUTABLE:-tmux-rex-bridge}" shell; then
    exit 0
  fi
fi

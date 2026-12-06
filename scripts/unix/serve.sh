#!/usr/bin/env bash
# llama-cpp-launchpad: pick a .gguf model and an interface with the arrow keys, then serve it
# with llama.cpp's llama-server and open it in your browser.
#
# Settings (all optional, via environment variables):
#   MODELS_DIR      folder with your .gguf files          (default: <project>/models)
#   LLAMA_SERVER    path to the llama-server binary       (default: auto-detected)
#   PORT            port to serve on                      (default: 8080)
#   UI              default | translation | tasks: skip the interface menu and use this one
#   KILL_EXISTING   1 = stop running llama-server first   (default: 1, set 0 to disable)
#   OPEN_BROWSER    1 = open the web UI when ready        (default: 1, set 0 to disable)
#   EXTRA_ARGS      extra flags passed to llama-server    (e.g. EXTRA_ARGS="-t 8 -c 8192")

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "$SCRIPT_DIR/../.." && pwd)"   # project root (scripts/unix -> root)
MODELS_DIR="${MODELS_DIR:-$ROOT_DIR/models}"
PORT="${PORT:-8080}"
KILL_EXISTING="${KILL_EXISTING:-1}"
OPEN_BROWSER="${OPEN_BROWSER:-1}"
UI_CHOICE="$(printf '%s' "${UI:-}" | tr '[:upper:]' '[:lower:]')"

# Colors (disabled when not writing to a terminal)
if [ -t 1 ]; then
  B=$'\e[1m'; D=$'\e[2m'; R=$'\e[0m'
  ORANGE=$'\e[38;5;208m'; GREEN=$'\e[32m'; CYAN=$'\e[36m'; RED=$'\e[31m'
else
  B=; D=; R=; ORANGE=; GREEN=; CYAN=; RED=
fi

trap 'printf "\e[?25h"' EXIT   # always restore the cursor

# --- Guard rails on EXTRA_ARGS (same rules as utils/chat_server.py unsafe_extra) --------------------------------
# llama-server always listens on this computer only (--host 127.0.0.1 below). EXTRA_ARGS come last and would win,
# so a network --host (unless LP_ALLOW_LAN=1) and flags that make llama-server download a model by itself are refused.
# Any flag that is not in ALLOWED_FLAGS is refused too (LP_ALLOW_ANY_ARGS=1 turns that off; the download refusal and
# the --host rule stay). ALLOWED_FLAGS is the same list as utils/chat_server.py (tests/test_harness.py compares them).
ALLOWED_FLAGS="
-t --threads -tb --threads-batch -C --cpu-mask -Cr --cpu-range --cpu-strict --prio --poll -Cb --cpu-mask-batch
-Crb --cpu-range-batch --cpu-strict-batch --prio-batch --poll-batch
-c --ctx-size -n --predict --n-predict -b --batch-size -ub --ubatch-size --keep --swa-full -fa --flash-attn
--perf --no-perf -e --escape --no-escape
--rope-scaling --rope-scale --rope-freq-base --rope-freq-scale --yarn-orig-ctx --yarn-ext-factor
--yarn-attn-factor --yarn-beta-slow --yarn-beta-fast
-kvo --kv-offload -nkvo --no-kv-offload --repack -nr --no-repack --no-host -ctk --cache-type-k -ctv --cache-type-v
-lm --load-mode -lzm --lazy-mode --mmap --no-mmap --mlock --numa -dev --device
-ot --override-tensor -cmoe --cpu-moe -ncmoe --n-cpu-moe --moe-cache-mib --moe-cache-cpu-share -ncffn --n-cpu-ffn
-ngl --gpu-layers --n-gpu-layers -sm --split-mode -ts --tensor-split -mg --main-gpu
-fit --fit -fitt --fit-target -fitc --fit-ctx --check-tensors --override-kv --op-offload --no-op-offload
--lora --lora-scaled --lora-init-without-apply
--control-vector --control-vector-scaled --control-vector-layer-range
--log-disable --log-colors --log-jsonl --no-log-jsonl -v --verbose --log-verbose -lv --verbosity --log-verbosity
--log-prefix --no-log-prefix --log-timestamps --no-log-timestamps --offline
--spec-draft-type-k -ctkd --cache-type-k-draft --spec-draft-type-v -ctvd --cache-type-v-draft
--samplers -s --seed --sampler-seq --sampling-seq --ignore-eos --temp --temperature --top-k --top-p --min-p
--top-nsigma --top-n-sigma --xtc-probability --xtc-threshold --typical --typical-p --repeat-last-n
--repeat-penalty --presence-penalty --frequency-penalty --dry-multiplier --dry-base --dry-allowed-length
--dry-penalty-last-n --dry-sequence-breaker --adaptive-target --adaptive-decay --dynatemp-range --dynatemp-exp
--mirostat --mirostat-lr --mirostat-ent -l --logit-bias --grammar --grammar-file -j --json-schema -jf
--json-schema-file -bs --backend-sampling --defrag-thold
--spec-draft-threads -td --threads-draft --spec-draft-threads-batch -tbd --threads-batch-draft
--spec-draft-cpu-mask -Cd --cpu-mask-draft --spec-draft-cpu-range -Crd --cpu-range-draft
--spec-draft-cpu-strict --cpu-strict-draft --spec-draft-prio --prio-draft --spec-draft-poll --poll-draft
--spec-draft-cpu-mask-batch -Cbd --cpu-mask-batch-draft --spec-draft-cpu-strict-batch --cpu-strict-batch-draft
--spec-draft-prio-batch --prio-batch-draft --spec-draft-poll-batch --poll-batch-draft
--spec-draft-override-tensor -otd --override-tensor-draft --spec-draft-cpu-moe -cmoed --cpu-moe-draft
--spec-draft-n-cpu-moe --spec-draft-ncmoe -ncmoed --n-cpu-moe-draft --spec-draft-n-max --spec-draft-n-min
--spec-draft-n-ubatch --spec-synth-len --spec-synth-rates --spec-draft-p-split --draft-p-split --spec-draft-p-min
--draft-p-min --spec-draft-backend-sampling --no-spec-draft-backend-sampling --spec-draft-sampling
--spec-draft-device -devd --device-draft --spec-draft-ngl -ngld --gpu-layers-draft --n-gpu-layers-draft
--spec-draft-model -md --model-draft --spec-type
--spec-ngram-mod-n-min --spec-ngram-mod-n-max --spec-ngram-mod-n-match
--spec-ngram-simple-size-n --spec-ngram-simple-size-m --spec-ngram-simple-min-hits
--spec-ngram-map-k-size-n --spec-ngram-map-k-size-m --spec-ngram-map-k-min-hits
--spec-ngram-map-k4v-size-n --spec-ngram-map-k4v-size-m --spec-ngram-map-k4v-min-hits
--kv-unified-per-slot -ctxcp --ctx-checkpoints --swa-checkpoints -cms --checkpoint-min-step -cram --cache-ram
-kvu --kv-unified -no-kvu --no-kv-unified --cache-idle-slots --no-cache-idle-slots
--context-shift --no-context-shift -r --reverse-prompt -sp --special --warmup --no-warmup --spm-infill --pooling
-np --parallel -cb --cont-batching -nocb --no-cont-batching
-mm --mmproj --mmproj-auto --no-mmproj --no-mmproj-auto --mmproj-offload --no-mmproj-offload -mmdev
--mmproj-device --image-min-tokens --image-max-tokens --mtmd-batch-max-tokens --video-fps
--video-timestamp-interval -a --alias --tags --embd-normalize --host
--ui --webui --no-ui --no-webui --embedding --embeddings --rerank --reranking --chat-template-kwargs
-to --timeout --sse-ping-interval --threads-http --cache-prompt --no-cache-prompt --cache-reuse --metrics
--slots --no-slots -sps --slot-prompt-similarity --sleep-idle-seconds --tts-lang --tts-voice
--jinja --no-jinja --reasoning-format -rea --reasoning --reasoning-effort --reasoning-budget
--reasoning-budget-message --reasoning-preserve --no-reasoning-preserve --chat-template --chat-template-file
--skip-chat-parsing --no-skip-chat-parsing --prefill-assistant --no-prefill-assistant
"
allowed_flags=" ${ALLOWED_FLAGS//$'\n'/ } "
refuse_extra() { echo "${RED}$1${R}" >&2; exit 2; }
set -f                       # split EXTRA_ARGS on whitespace without expanding * or ?
extra_list=($EXTRA_ARGS)
set +f
i=0
while [ $i -lt ${#extra_list[@]} ]; do
  a="${extra_list[$i]}"; flag="${a%%=*}"
  case "$flag" in --*) flag="${flag//_/-}" ;; esac   # llama.cpp reads _ as - in long option names
  case "$flag" in
    -hf*|--hf-*|-mu|--model-url|-mmu|--mmproj-url|-dr|--docker-repo|--embd-gemma-default|--fim-qwen-*-default|--fim-qwen-*-spec|--gpt-oss-*-default|--vision-gemma-*-default)
      refuse_extra "EXTRA_ARGS contains $flag, which makes llama-server download a model by itself (no SHA-256 check). Download models with the setup page instead." ;;
    --host)
      if [ "${LP_ALLOW_LAN:-}" != "1" ]; then
        if [ "$a" != "$flag" ]; then value="${a#*=}"; else value="${extra_list[$((i + 1))]:-}"; fi
        case "$value" in
          127.0.0.1|localhost|::1) ;;
          *) refuse_extra "EXTRA_ARGS asks llama-server to listen on ${value:-(nothing given)}, which lets other computers on your network use the model, with no password. Remove --host from EXTRA_ARGS, or set LP_ALLOW_LAN=1 if you really want that." ;;
        esac
      fi ;;
  esac
  if [ "${LP_ALLOW_ANY_ARGS:-}" != "1" ]; then
    case "$flag" in
      -[0-9.]*) ;;                                     # a negative number after a flag is its value
      -*) case "$allowed_flags" in
            *" $flag "*) ;;
            *) refuse_extra "EXTRA_ARGS contains $flag, which is not on the list of llama-server flags this launcher passes on (speed, memory, sampling, context, chat template and similar settings). Flags that fetch files, open a proxy or tools, or change what llama-server serves or listens on are left out. Remove it, or set LP_ALLOW_ANY_ARGS=1 to pass any flag (downloads and a network --host stay refused)." ;;
          esac ;;
    esac
  fi
  i=$((i + 1))
done

# --- Locate llama-server -----------------------------------------------------
find_llama_server() {
  if [ -n "$LLAMA_SERVER" ]; then echo "$LLAMA_SERVER"; return; fi
  local c
  for c in "$(command -v llama-server 2>/dev/null)" \
           "$ROOT_DIR/bin/llama-server" \
           "$HOME/llama.cpp/build/bin/llama-server"; do
    [ -n "$c" ] && [ -x "$c" ] && { echo "$c"; return; }
  done
}
LLAMA_SERVER="$(find_llama_server)"
if [ -z "$LLAMA_SERVER" ] || [ ! -x "$LLAMA_SERVER" ]; then
  echo "${RED}Could not find llama-server.${R}"
  echo "Looked in: \$LLAMA_SERVER, your PATH, $ROOT_DIR/bin, ~/llama.cpp/build/bin"
  echo
  echo "Install llama.cpp, for example:"
  case "$(uname -s)" in
    Darwin) echo "  brew install llama.cpp" ;;
    *)      echo "  download a release from https://github.com/ggml-org/llama.cpp/releases" ;;
  esac
  echo "Then put it on your PATH or in $ROOT_DIR/bin (see README.md), or run:"
  echo "  LLAMA_SERVER=/path/to/llama-server $0"
  exit 1
fi

# --- Stop any running server -------------------------------------------------
if [ "$KILL_EXISTING" = "1" ] && pgrep -x llama-server >/dev/null 2>&1; then
  printf "%s●%s Stopping running llama-server... " "$ORANGE" "$R"
  pkill -x llama-server
  for _ in $(seq 1 50); do pgrep -x llama-server >/dev/null 2>&1 || break; sleep 0.1; done
  echo "done"
fi

# --- Weekly nudge: offer to check for new models that fit this machine ------------
# (silent unless interactive, set up before, and the check is due; CHECK_DAYS=0 disables)
PY="$(command -v python3 || command -v python)"   # model-setup is optional: skipped without Python
[ -n "$PY" ] && "$PY" "$ROOT_DIR/utils/model_setup.py" --weekly-prompt

# --- Collect models (skip multimodal projector files) ------------------------
# A split model (name-00001-of-00003.gguf ...) is one model: list its first part once, sized as the whole set,
# and leave out the other parts and any set that is missing a part (llama-server must start from part 1).
models=(); sizes=()
shard_re='^(.*)-([0-9]{5})-of-([0-9]{5})\.gguf$'
for f in "$MODELS_DIR"/*.gguf; do
  [ -f "$f" ] || continue
  base="$(basename "$f")"
  # vision projectors (mmproj), also when saved under a repo-prefixed name: loaded with a model, not models
  case "$(printf '%s' "$base" | tr '[:upper:]' '[:lower:]')" in *mmproj*) continue ;; esac
  parts=("$f")
  if [[ $base =~ $shard_re ]]; then
    stem="${BASH_REMATCH[1]}"; n=$((10#${BASH_REMATCH[2]})); total=$((10#${BASH_REMATCH[3]}))
    [ "$n" -eq 1 ] || continue
    parts=()
    for ((i = 1; i <= total; i++)); do
      part="$MODELS_DIR/$(printf '%s-%05d-of-%05d.gguf' "$stem" "$i" "$total")"
      [ -f "$part" ] && parts+=("$part")
    done
    [ "${#parts[@]}" -eq "$total" ] || continue
  fi
  models+=("$base")
  sizes+=("$(du -ch "${parts[@]}" | tail -n 1 | cut -f1)")
done
if [ ${#models[@]} -eq 0 ]; then
  echo "${RED}No .gguf models found in $MODELS_DIR${R}"
  if [ -n "$PY" ]; then
    echo "Not sure which model suits your machine? ${B}model-setup${R} picks one for you:"
    echo "  ./scripts/unix/model-setup.sh"
    if [ -t 0 ]; then
      printf 'Run it now? %s[Y/n]%s ' "$D" "$R"; read -r ans
      case "$ans" in n|N|no) ;; *) exec "$PY" "$ROOT_DIR/utils/model_setup.py" ;; esac
    fi
  else
    echo "Download one, e.g. from https://huggingface.co/ggml-org (see README.md)."
  fi
  exit 1
fi

# --- Arrow-key menu ----------------------------------------------------------
# Usage: set M_ITEMS and M_NOTES (same length), call menu_select "Heading"; the chosen index is in M_SEL.
draw_items() {
  local i
  for i in "${!M_ITEMS[@]}"; do
    if [ "$i" -eq "$sel" ]; then
      printf "  %s❯ %-42s%s %s%8s%s\e[K\n" "$ORANGE$B" "${M_ITEMS[$i]}" "$R" "$CYAN" "${M_NOTES[$i]}" "$R"
    else
      printf "    %s%-42s %8s%s\e[K\n" "$D" "${M_ITEMS[$i]}" "${M_NOTES[$i]}" "$R"
    fi
  done
}

menu_select() {
  local title="$1" n=${#M_ITEMS[@]} sel=0 key rest last=$(( ${#M_ITEMS[@]} - 1 ))
  echo "  ${B}${title}${R}  ${D}↑/↓ move · enter select · q quit${R}"
  echo
  printf "\e[?25l"
  draw_items
  while true; do
    IFS= read -rsn1 key
    if [[ $key == $'\e' ]]; then
      read -rsn2 -t 1 rest
      case "$rest" in
        '[A') [ "$sel" -gt 0 ] && sel=$((sel - 1)) ;;
        '[B') [ "$sel" -lt "$last" ] && sel=$((sel + 1)) ;;
      esac
    elif [[ $key == "" ]]; then
      break
    elif [[ $key == k ]]; then [ "$sel" -gt 0 ] && sel=$((sel - 1))
    elif [[ $key == j ]]; then [ "$sel" -lt "$last" ] && sel=$((sel + 1))
    elif [[ $key == q ]]; then printf "\e[?25h\n"; exit 0
    fi
    printf "\e[%dA" "$n"
    draw_items
  done
  # Collapse the menu (items + blank line + heading) so the next step starts clean
  printf "\e[%dA\e[J\e[?25h" "$((n + 2))"
  M_SEL=$sel
}

interactive=0
[ -t 0 ] && [ -t 1 ] && interactive=1

# --- Step 1: model -----------------------------------------------------------
if [ "$interactive" = 1 ]; then
  echo
  echo "  ${ORANGE}${B}✻ llama-cpp-launchpad${R}  ${D}local model server${R}"
  echo "  ${D}$MODELS_DIR${R}"
  echo
  M_ITEMS=("${models[@]}"); M_NOTES=("${sizes[@]}")
  menu_select "Choose a model"
  model_idx=$M_SEL
else
  read -r n; model_idx=$((n - 1))
  [ "$model_idx" -ge 0 ] && [ "$model_idx" -lt ${#models[@]} ] || { echo "Invalid model choice"; exit 1; }
fi
name="${models[$model_idx]}"

# --- Step 2: interface -------------------------------------------------------
UI_NAMES=("llama.cpp Default" "Translation" "Tasks")
UI_KEYS=("default" "translation" "tasks")
ui_idx=-1
for i in "${!UI_KEYS[@]}"; do [ "$UI_CHOICE" = "${UI_KEYS[$i]}" ] && ui_idx=$i; done
[ "$interactive" = 1 ] && echo "  ${GREEN}✔${R} ${D}Model${R}      ${B}$name${R}"
if [ "$ui_idx" -lt 0 ]; then
  if [ "$interactive" = 1 ]; then
    echo
    M_ITEMS=("${UI_NAMES[@]}"); M_NOTES=("built-in chat" "translator" "summarize, explain code, rewrite")
    menu_select "Choose an interface"
    ui_idx=$M_SEL
  else
    read -r u || u=1
    ui_idx=$(( ${u:-1} - 1 ))
    [ "$ui_idx" -ge 0 ] && [ "$ui_idx" -lt ${#UI_KEYS[@]} ] || { echo "Invalid interface choice"; exit 1; }
  fi
fi
echo "  ${GREEN}✔${R} ${D}Interface${R}  ${B}${UI_NAMES[$ui_idx]}${R}"
UI_MODE="${UI_KEYS[$ui_idx]}"

# --- Serve -------------------------------------------------------------------
URL="http://localhost:$PORT"
echo
echo "  ${GREEN}●${R} Loading ${B}$name${R}"
echo "  ${D}Serving at${R} ${CYAN}$URL${R}  ${D}(Ctrl+C to stop)${R}"
echo

# Open the browser once the server is up
if [ "$OPEN_BROWSER" = "1" ]; then
  opener="$(command -v xdg-open || command -v open)"
  if [ -n "$opener" ]; then
    (
      for _ in $(seq 1 120); do
        if curl -s -o /dev/null "$URL/health"; then "$opener" "$URL" >/dev/null 2>&1; exit 0; fi
        sleep 1
      done
    ) &
  fi
fi

ui_args=()
if [ "$UI_MODE" != "default" ]; then             # translation, tasks: a page of this project, served with --path
  if [ -f "$ROOT_DIR/ui/$UI_MODE/index.html" ]; then
    ui_args=(--path "$ROOT_DIR/ui/$UI_MODE")
  else
    echo "${RED}${UI_NAMES[$ui_idx]} UI not found at $ROOT_DIR/ui/$UI_MODE, using the default.${R}"
  fi
fi

# --- Image support: the projector downloaded from the same repo as the model (both carry a .source record) ----
# Passed only when this llama-server lists --mmproj in its --help (an old build would refuse to start).
mmproj_args=()
if [ -f "$MODELS_DIR/$name.source" ]; then
  repo="$(cat "$MODELS_DIR/$name.source")"
  for f in "$MODELS_DIR"/*.gguf; do
    case "$(basename "$f" | tr '[:upper:]' '[:lower:]')" in *mmproj*) ;; *) continue ;; esac
    [ -f "$f.source" ] && [ "$(cat "$f.source")" = "$repo" ] || continue
    if "$LLAMA_SERVER" --help 2>&1 | grep -qE -- '(^|[[:space:],])--mmproj([[:space:],]|$)'; then
      mmproj_args=(--mmproj "$f")
      echo "  ${D}Image support${R} $(basename "$f")"
    else
      echo "  ${D}Image support file found, but this llama-server has no --mmproj: not loaded${R}"
    fi
    break
  done
fi

# --- Settings saved for this model on the setup page (model_setup.py --profile-args: one argument per line, already
# checked against this llama-server's --help). They go before EXTRA_ARGS, so flags set there still win.
profile_args=()
if [ -n "$PY" ]; then
  while IFS= read -r a; do
    a="${a%$'\r'}"
    [ -n "$a" ] && profile_args+=("$a")
  done < <(LLAMA_SERVER="$LLAMA_SERVER" "$PY" "$ROOT_DIR/utils/model_setup.py" --profile-args "$name" 2>/dev/null)
  [ ${#profile_args[@]} -gt 0 ] && echo "  ${D}Settings saved on the setup page:${R} ${profile_args[*]}"
fi

exec "$LLAMA_SERVER" -m "$MODELS_DIR/$name" --host 127.0.0.1 --port "$PORT" ${ui_args[@]+"${ui_args[@]}"} ${mmproj_args[@]+"${mmproj_args[@]}"} ${profile_args[@]+"${profile_args[@]}"} ${extra_list[@]+"${extra_list[@]}"}

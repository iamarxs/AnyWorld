suite=""
input_style="imperative"
compaction_args=()
for arg in "$@"; do
    case "$arg" in
        --extended|--all)
            if [ -n "$suite" ]; then
                echo "Specify only one scenario suite." >&2
                exit 2
            fi
            suite="$arg"
            ;;
        --first-person) input_style="first-person" ;;
        --force-compaction) compaction_args=(--force-compaction) ;;
        *) echo "Usage: bash runbench.sh [--extended|--all] [--first-person] [--force-compaction]" >&2; exit 2 ;;
    esac
done
case "$suite" in
    "") scenarios="both-fail partial-success clear-winner tied-success" ;;
    --extended) scenarios="independent-actions pickpocket-failure pickpocket-success multiple-observers private-assignments long-secret-session" ;;
    --all) scenarios="both-fail partial-success clear-winner tied-success independent-actions pickpocket-failure pickpocket-success multiple-observers private-assignments long-secret-session" ;;
esac
if [ "$input_style" = "first-person" ]; then
    output_dir="${BENCH_OUTPUT_DIR:-benchmarks/first-person-results}"
    suffix="-first-person"
else
    output_dir="${BENCH_OUTPUT_DIR:-.}"
    suffix=""
fi
mkdir -p -- "$output_dir" || exit 1
for scenario in $scenarios; do
    ./venv/Scripts/python.exe -B -m benchmarks.check_secret_actions \
        --live --scenario "$scenario" --input-style "$input_style" "${compaction_args[@]}" \
        --output "$output_dir/secret-$scenario$suffix.json"
done

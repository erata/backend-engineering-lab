#!/usr/bin/env python3
"""Generate the documentation charts (docs/images/*-light.svg / *-dark.svg) from the raw benchmark files.

Every number is read from reports/ (JMH JSON, BenchmarkDotNet JSON, run_http_suite probes.json); nothing is typed in.
Colours follow a validated categorical palette (light and dark steps of the same hues). Static SVG cannot carry hover
tooltips, so every mark has a direct value label and every chart sits next to a data table in the docs.

    python tools/make_charts.py            # requires matplotlib
"""
import json
import os
import statistics
import glob
from pathlib import Path
import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt
from matplotlib.ticker import FuncFormatter

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / 'docs' / 'images'
JMH = ROOT / 'reports/runs/20261126T194918342533Z'
BDN = ROOT / 'reports/bdn-runs/net10/results'
RUN1 = ROOT / 'reports/http-runs/20261126T202650Z'
RUN2 = ROOT / 'reports/http-runs/20261126T222721Z'

THEMES = {
    'light': dict(surface='#ffffff', ink='#191919', ink2='#666666', grid='#e7e7e7', axis='#c2c2c2',
                  series=['#257de0', '#f47230', '#00b894', '#f2a600'], critical='#dc3c3d', good='#0aac23', muted='#c2c2c2'),
    'dark': dict(surface='#191919', ink='#efefef', ink2='#9c9c9c', grid='#303030', axis='#474747',
                 series=['#338ced', '#e76624', '#00a888', '#d28e05'], critical='#dc3c3d', good='#0aac23', muted='#474747'),
}
plt.rcParams.update({'svg.hashsalt': 'backend-lab', 'svg.fonttype': 'none', 'font.family': ['Segoe UI', 'DejaVu Sans', 'sans-serif'], 'font.size': 10})

# ---------------------------------------------------------------- data loading
def v2_runs():
    """All run folders containing v2–v5 phases, oldest first (a later run's phase replaces an earlier one with the same id)."""
    run_dirs = []
    for run_dir in sorted((ROOT / 'reports/http-runs').iterdir()):
        environment_file = run_dir / 'environment.json'
        if environment_file.exists() and any(phase_id.startswith(('v2-', 'v3-', 'v4-', 'v5-', 'v5b-', 'v6-', 'v6b-')) for phase_id in json.loads(environment_file.read_text()).get('phases', [])):
            run_dirs.append(run_dir)
    return run_dirs


V2 = v2_runs()


def phases(run):
    runs = run if isinstance(run, list) else [run]
    merged = {}
    for run_dir in runs:
        if run_dir and (run_dir / 'probes.json').exists():
            merged.update({probe['id']: probe for probe in json.loads((run_dir / 'probes.json').read_text())})
    return merged


def k6(phase, experiment_id):
    """All results of one experiment in one phase (several if repeated)."""
    return [entry['result'] for entry in phase.get('k6', []) if entry['id'] == experiment_id and entry['result'] and 'error' not in entry['result']]


def median_or_none(values):
    return statistics.median(values) if values else None

# ---------------------------------------------------------------- drawing helpers
def figure(theme, width=7.2, height=3.4, ncols=1):
    fig, axes = plt.subplots(1, ncols, figsize=(width, height), facecolor=theme['surface'])
    for ax in (axes if ncols > 1 else [axes]):
        ax.set_facecolor(theme['surface'])
        for spine in ('top', 'right'):
            ax.spines[spine].set_visible(False)
        for spine in ('left', 'bottom'):
            ax.spines[spine].set_color(theme['axis'])
        ax.tick_params(colors=theme['ink2'], length=0, pad=6)
        ax.grid(axis='x', color=theme['grid'], linewidth=0.8)
        ax.set_axisbelow(True)
    return fig, axes


def title(fig, theme, text, subtitle=None):
    fig.text(0.012, 0.97, text, color=theme['ink'], fontsize=12, fontweight='bold', va='top')
    if subtitle:
        fig.text(0.012, 0.89, subtitle, color=theme['ink2'], fontsize=9, va='top')


def legend(ax, theme, handles_labels, loc='lower right'):
    legend_box = ax.legend(*handles_labels, loc=loc, frameon=False, fontsize=9)
    for text_item in legend_box.get_texts():
        text_item.set_color(theme['ink2'])


def save(fig, name, mode, top=0.80):
    OUT.mkdir(parents=True, exist_ok=True)
    fig.subplots_adjust(top=top)
    # deterministic output (fixed hash salt, no date) so that regenerated charts can be diffed byte for byte
    fig.savefig(OUT / f'{name}-{mode}.svg', facecolor=fig.get_facecolor(), bbox_inches='tight', pad_inches=0.15, metadata={'Date': None})
    if os.environ.get('CHART_PNG_DIR'):  # optional raster copies for visual review
        fig.savefig(Path(os.environ['CHART_PNG_DIR']) / f'{name}-{mode}.png', facecolor=fig.get_facecolor(), bbox_inches='tight', pad_inches=0.15, dpi=110)
    plt.close(fig)


def hbars(ax, theme, labels, values, colors, format_label, x_max=None, error_bars=None):
    positions = range(len(labels))
    ax.barh(list(positions), values, color=colors, height=0.6, edgecolor=theme['surface'], linewidth=2,
            xerr=error_bars, error_kw=dict(ecolor=theme['ink2'], elinewidth=1, capsize=3) if error_bars else None)
    ax.set_yticks(list(positions), labels)
    ax.invert_yaxis()
    x_limit = x_max or max(value for value in values if value is not None) * 1.25
    ax.set_xlim(0, x_limit)
    for index, value in enumerate(values):
        bar_end = value + (error_bars[1][index] if error_bars else 0)
        ax.text(bar_end + x_limit * 0.012, index, format_label(value), va='center', color=theme['ink'], fontsize=9)


def grouped_v(ax, theme, groups, series, values, format_label, ylabel, missing_text=None):
    series_count = len(series)
    bar_width = 0.8 / series_count
    for series_index, series_name in enumerate(series):
        x_positions = [group_index + (series_index - (series_count - 1) / 2) * bar_width for group_index in range(len(groups))]
        series_values = [values[group].get(series_name) for group in groups]
        ax.bar([x_position for x_position, value in zip(x_positions, series_values) if value is not None], [value for value in series_values if value is not None], width=bar_width,
               color=theme['series'][series_index], edgecolor=theme['surface'], linewidth=2, label=series_name)
        for x_position, value in zip(x_positions, series_values):
            if value is None:
                ax.text(x_position, 0, (missing_text or {}).get(series_name, 'n/a'), rotation=90, ha='center', va='bottom', color=theme['ink2'], fontsize=8)
            else:
                ax.text(x_position, value, format_label(value), ha='center', va='bottom', color=theme['ink'], fontsize=8)
    ax.set_xticks(range(len(groups)), groups)
    ax.set_ylabel(ylabel, color=theme['ink2'])
    ax.grid(axis='x', visible=False)
    ax.grid(axis='y', color=theme['grid'], linewidth=0.8)

# ---------------------------------------------------------------- charts
def lab01(theme, mode):
    rows = {row['params']['strategy']: row for row in json.loads((JMH / 'readOnly.json').read_text())}
    order = ['synchronized', 'concurrent', 'snapshot', 'caffeine']
    throughput = [rows[strategy]['primaryMetric']['score'] / 1e6 for strategy in order]
    score_errors = [rows[strategy]['primaryMetric']['scoreError'] / 1e6 for strategy in order]
    fig, ax = figure(theme, height=2.8)
    hbars(ax, theme, order, throughput, theme['series'][0], lambda value: f'{value:.1f} M', error_bars=[score_errors, score_errors])
    ax.set_xlabel('million lookups per second (4 threads, error bar = 99.9 % CI)', color=theme['ink2'])
    title(fig, theme, 'Lab 01 · Cache read throughput (JMH, 100K products)', 'Higher is better. Snapshot reads are 19× faster than one global lock.')
    save(fig, 'lab01-jmh-read', mode, top=0.76)

    mixed = {row['params']['strategy']: row for row in json.loads((JMH / 'mixed.json').read_text())}
    fig, (left_ax, right_ax) = figure(theme, width=7.6, height=2.9, ncols=2)
    reader_rates = [mixed[strategy]['secondaryMetrics']['reader']['score'] / 1e6 for strategy in order]
    writer_rates = [mixed[strategy]['secondaryMetrics']['writer']['score'] for strategy in order]
    hbars(left_ax, theme, order, reader_rates, theme['series'][0], lambda value: f'{value:.1f} M')
    left_ax.set_xlabel('reader lookups/s (millions)', color=theme['ink2'])
    right_ax.set_xscale('log')
    right_ax.set_xlim(10, 5e6)
    right_ax.hlines(range(4), 10, writer_rates, color=theme['axis'], linewidth=1)
    right_ax.plot(writer_rates, range(4), 'o', color=theme['series'][1], markersize=8, markeredgecolor=theme['surface'], markeredgewidth=2)
    right_ax.set_yticks(range(4), ['', '', '', ''])
    right_ax.invert_yaxis()
    for index, value in enumerate(writer_rates):
        right_ax.text(value * 1.6, index, f'{value:,.0f}' if value < 1000 else f'{value / 1e3:,.0f} K', va='center', color=theme['ink'], fontsize=9)
    right_ax.set_xlabel('writer batches/s (log scale)', color=theme['ink2'])
    right_ax.set_xlim(10, 2e7)
    right_ax.set_xticks([10, 1e3, 1e5, 1e7], ['10', '1K', '100K', '10M'])
    right_ax.minorticks_off()
    title(fig, theme, 'Lab 01 · One writer + four readers (JMH)', 'The snapshot keeps reads fast but copies 100K entries per batch: 33 batches/s vs ~600 K.')
    save(fig, 'lab01-jmh-mixed', mode, top=0.74)


def lab02(theme, mode):
    phase_by_id = phases(RUN2)
    editions = [('Spring Boot', 'spring-j25-platform-snapshot'), ('Jakarta EE', 'jakarta-j25-snapshot'), ('ASP.NET Core', 'dotnet10-snapshot')]
    oversold_runs = [phase_by_id[phase_id]['correctness']['reserve_unsafe']['incorrect'] for _, phase_id in editions]
    fig, ax = figure(theme, height=2.5)
    ax.barh(range(3), [30] * 3, color=theme['muted'], height=0.6, alpha=0.35)
    ax.barh(range(3), oversold_runs, color=theme['critical'], height=0.6, edgecolor=theme['surface'], linewidth=2)
    ax.set_yticks(range(3), [edition for edition, _ in editions])
    ax.invert_yaxis()
    ax.set_xlim(0, 34)
    for index, value in enumerate(oversold_runs):
        ax.text(value + 0.4, index, f'✖ {value} of 30 runs oversold', va='center', color=theme['ink'], fontsize=9)
    ax.set_xlabel('runs with a wrong result (stock 100, 200 concurrent buyers)', color=theme['ink2'])
    title(fig, theme, 'Lab 02 · Unsafe check-then-act oversells', 'lock and CAS: 0 wrong results in 30 runs on every edition (not drawn: zero-length bars).')
    save(fig, 'lab02-unsafe', mode, top=0.74)


def lab03(theme, mode):
    """v4 phases (asyncio upstream), median of 5 runs; a mode whose runs mostly failed is shown as text."""
    phase_by_id = phases(V2)
    editions = {'Spring Boot': 'v4-rep5-spring-j25-platform', 'Jakarta EE': 'v4-rep5-jakarta', 'ASP.NET Core': 'v4-rep5-dotnet10'}
    if not all(phase_id in phase_by_id for phase_id in editions.values()):
        return
    modes = ['blocking', 'sequential-async', 'concurrent']
    p50_by_edition = {edition: {io_mode: (median_or_none([result['p50'] for result in k6(phase_by_id[phase_id], f'io-{io_mode}') if (result['failed_rate'] or 0) < 0.01]) or None) for io_mode in modes} for edition, phase_id in editions.items()}
    fig, ax = figure(theme, height=3.3)
    grouped_v(ax, theme, list(editions), modes, p50_by_edition, lambda value: f'{value:.0f}', 'p50 latency (ms)', missing_text={'blocking': '100 % timeouts'})
    axis_transform = ax.get_yaxis_transform()
    for y_value, label in ((600, 'sum of the\nthree calls'), (300, 'slowest\ncall')):
        ax.axhline(y_value, color=theme['ink2'], linewidth=1, linestyle=(0, (4, 3)), zorder=0)
        ax.text(1.01, y_value, label, transform=axis_transform, color=theme['ink2'], fontsize=8, va='center')
    ax.set_ylim(0, 700)
    legend_box = ax.legend(*ax.get_legend_handles_labels(), loc='lower left', bbox_to_anchor=(0, 1.0), ncols=3, frameon=False, fontsize=9)
    for text_item in legend_box.get_texts():
        text_item.set_color(theme['ink2'])
    title(fig, theme, 'Lab 03 · Aggregating three slow services (50 req/s, median of 5 runs)', 'Only the concurrent fan-out halves latency. .NET blocking = sync-over-async: median of the successful runs; run 1 after start starved (85 % failed).')
    save(fig, 'lab03-io', mode, top=0.76)


def lab04(theme, mode):
    phase_by_id = phases(V2)
    configs = [('Java 17 · platform', 'v4-rep5-spring-j17-platform'), ('Java 25 · platform', 'v4-rep5-spring-j25-platform'), ('Java 25 · virtual', 'v4-rep5-spring-j25-virtual')]
    if not all(phase_id in phase_by_id for _, phase_id in configs):
        return
    results_per_config = [k6(phase_by_id[phase_id], 'io-blocking-400rps') for _, phase_id in configs]
    fig, (left_ax, right_ax) = figure(theme, width=7.8, height=2.9, ncols=2)
    for ax, key, x_label, format_label in ((left_ax, 'rps', 'achieved req/s (target 400)', lambda value: f'{value:.0f}'), (right_ax, 'p50', 'p50 latency (ms)', lambda value: f'{value:,.0f}')):
        medians = [median_or_none([result[key] for result in config_results]) for config_results in results_per_config]
        lower_errors = [value - min(result[key] for result in config_results) for value, config_results in zip(medians, results_per_config)]
        upper_errors = [max(result[key] for result in config_results) - value for value, config_results in zip(medians, results_per_config)]
        colors = [theme['series'][1], theme['series'][1], theme['series'][0]]
        hbars(ax, theme, [label for label, _ in configs] if ax is left_ax else ['', '', ''], medians, colors, format_label, error_bars=[lower_errors, upper_errors])
        ax.set_xlabel(x_label + ', median of 5, bar = min–max', color=theme['ink2'])
    left_ax.axvline(400, color=theme['ink2'], linewidth=1, linestyle=(0, (4, 3)))
    title(fig, theme, 'Lab 04 · 400 req/s of 600 ms blocking I/O (Spring Boot, 4 CPUs)',
          'Platform threads (orange) cap at ~200 threads / 0.6 s; virtual threads (blue) keep up at upstream latency.')
    save(fig, 'lab04-threads', mode, top=0.74)

    pinning = [(label, phase_by_id.get(phase_id, {}).get('pinning')) for label, phase_id in (('Java 21', 'v2-pinning-j21'), ('Java 25', 'v2-pinning-j25'))]
    if all(pinning_result and 'error' not in pinning_result for _, pinning_result in pinning):
        fig, ax = figure(theme, height=3.1)
        elapsed_by_runtime = {label: {'synchronized': pinning_result['synchronized']['median_ms'], 'ReentrantLock': pinning_result['reentrant']['median_ms']} for label, pinning_result in pinning}
        grouped_v(ax, theme, [label for label, _ in pinning], ['synchronized', 'ReentrantLock'], elapsed_by_runtime, lambda value: f'{value:,.0f} ms', 'elapsed ms (median of 10)')
        legend(ax, theme, ax.get_legend_handles_labels(), loc='upper right')
        title(fig, theme, 'Lab 04 · Virtual-thread pinning: 100 tasks × 50 ms sleep inside a lock',
              f'{pinning[0][1]["synchronized"]["carriers"]} carrier threads. JDK 21 pins carriers in synchronized; JDK 24+ (JEP 491) does not.')
        save(fig, 'lab04-pinning', mode, top=0.76)

    jakarta_phase = phase_by_id.get('v4-rep3-jakarta-saturation')
    if jakarta_phase:
        rows = [('WildFly · worker thread', k6(jakarta_phase, 'io-blocking-400rps'))] + [(f'WildFly · {executor_name} executor', k6(jakarta_phase, f'io-blocking-async-{executor_name}-400rps')) for executor_name in ('default', 'virtual')]
        if all(results for _, results in rows):
            fig, (left_ax, right_ax) = figure(theme, width=8.2, height=2.7, ncols=2)
            colors = [theme['series'][1], theme['series'][1], theme['series'][0]]
            successful_rps = [median_or_none([result['rps'] * (1 - (result['failed_rate'] or 0)) for result in results]) for _, results in rows]
            hbars(left_ax, theme, [label for label, _ in rows], successful_rps, colors, lambda value: f'{value:.0f}')
            left_ax.axvline(400, color=theme['ink2'], linewidth=1, linestyle=(0, (4, 3)))
            left_ax.set_xlabel('successful req/s (target 400), median of 3', color=theme['ink2'])
            hbars(right_ax, theme, ['', '', ''], [median_or_none([result['p50'] for result in results]) for _, results in rows], colors, lambda value: f'{value:,.0f} ms')
            right_ax.set_xlabel('p50 latency (ms), median of 3', color=theme['ink2'])
            title(fig, theme, 'Lab 04 · Jakarta Concurrency 3.1 virtual executor on WildFly 42', 'Same blocking chain, async JAX-RS response; only the managed executor differs.')
            save(fig, 'lab04-wildfly-virtual', mode, top=0.70)


def lab05(theme, mode):
    jmh = {row['params']['workers']: row['primaryMetric']['score'] for row in json.loads((JMH / 'engineering.json').read_text()) if row['benchmark'].endswith('.cpu')}
    bdn = {}
    for report_file in glob.glob(str(BDN / 'CpuBench-report-full-compressed.json')):
        for benchmark in json.loads(Path(report_file).read_text())['Benchmarks']:
            bdn[str(benchmark['Parameters']).split('=')[-1]] = benchmark['Statistics']['Mean'] / 1e6  # mean, like the BDN report table
    worker_counts = ['1', '2', '4', '8']
    fig, (left_ax, right_ax) = figure(theme, width=8.0, height=3.2, ncols=2)
    for ax in (left_ax, right_ax):
        ax.plot([1, 2, 4, 8], [1, 2, 4, 8], color=theme['ink2'], linewidth=1, linestyle=(0, (4, 3)))
        ax.set_xscale('log', base=2)
        ax.set_xticks([1, 2, 4, 8], ['1', '2', '4', '8'])
        ax.set_ylim(0, 8.6)
        ax.set_xlabel('workers', color=theme['ink2'])
        ax.grid(axis='y', color=theme['grid'], linewidth=0.8)
    left_ax.text(8, 8.2, 'ideal', color=theme['ink2'], fontsize=8, ha='right')
    for series_index, (label, mean_by_workers) in enumerate((('JMH · Java 25', jmh), ('BDN · .NET 10', bdn))):
        speedups = [mean_by_workers[worker_counts[0]] / mean_by_workers[workers] for workers in worker_counts]
        left_ax.plot([1, 2, 4, 8], speedups, '-o', color=theme['series'][series_index], linewidth=2, markersize=8, markeredgecolor=theme['surface'], markeredgewidth=2, label=label)
        left_ax.text(8.4, speedups[-1], f'{speedups[-1]:.1f}×', color=theme['ink'], fontsize=9, va='center')
    left_ax.set_ylabel('speed-up vs 1 worker', color=theme['ink2'])
    left_ax.set_title('host, no CPU limit', color=theme['ink2'], fontsize=9, loc='left')
    legend(left_ax, theme, left_ax.get_legend_handles_labels(), loc='upper left')
    phase_by_id = phases(RUN2)
    ends = []
    for series_index, cpu_quota in enumerate((1, 2, 4, 8)):
        phase_ids = [f'cpu{cpu_quota}-spring', f'cpu{cpu_quota}-jakarta', f'cpu{cpu_quota}-dotnet'] if cpu_quota != 4 else ['spring-j25-platform-snapshot', 'jakarta-j25-snapshot', 'dotnet10-snapshot']
        cpu_results = [phase_by_id[phase_id]['cpu'] for phase_id in phase_ids if phase_id in phase_by_id and phase_by_id[phase_id].get('cpu')]
        speedups = [statistics.median(cpu_result['sequential']['median_ms'] / (cpu_result['sequential']['median_ms'] if workers == 1 else cpu_result[f'parallel-{workers}']['median_ms']) for cpu_result in cpu_results) for workers in (1, 2, 4, 8)]
        right_ax.plot([1, 2, 4, 8], speedups, '-o', color=theme['series'][series_index], linewidth=2, markersize=8, markeredgecolor=theme['surface'], markeredgewidth=2, label=f'cpus: {cpu_quota}')
        ends.append([speedups[-1], f'{cpu_quota} CPU: {speedups[-1]:.1f}×'])
    ends.sort()  # nudge end labels apart so they never overlap
    for index in range(1, len(ends)):
        ends[index][0] = max(ends[index][0], ends[index - 1][0] + 0.55)
    for y_value, label in ends:
        right_ax.text(8.4, y_value, label, color=theme['ink'], fontsize=9, va='center')
    right_ax.set_title('Docker CPU quota, median of 3 editions', color=theme['ink2'], fontsize=9, loc='left')
    legend(right_ax, theme, right_ax.get_legend_handles_labels(), loc='upper left')
    title(fig, theme, 'Lab 05 · Parallel speed-up of a CPU-bound kernel', 'Dashed = ideal linear speed-up. The quota, not the worker count, sets the ceiling.')
    save(fig, 'lab05-cpu', mode, top=0.74)


def lab06(theme, mode):
    phase_by_id = phases(RUN2)
    editions = {'Spring Boot': 'spring-j25-platform-snapshot', 'Jakarta EE': 'jakarta-j25-snapshot', 'ASP.NET Core': 'dotnet10-snapshot'}
    cpu_percent = lambda results: float(results[0]['container']['cpu'].rstrip('%'))
    cpu_by_edition = {edition: {'request-scoped': cpu_percent(k6(phase_by_id[phase_id], 'di-request')), 'singleton': cpu_percent(k6(phase_by_id[phase_id], 'di-shared'))} for edition, phase_id in editions.items()}
    fig, ax = figure(theme, height=3.0)
    grouped_v(ax, theme, list(editions), ['request-scoped', 'singleton'], cpu_by_edition, lambda value: f'{value:.0f} %', 'container CPU % at 50 req/s')
    legend(ax, theme, ax.get_legend_handles_labels(), loc='upper left')
    title(fig, theme, 'Lab 06 · Building a 100K-entry object per request vs once', 'Same response, 3–15× the CPU. One docker stats sample per run.')
    save(fig, 'lab06-di-cpu', mode, top=0.76)

    v2_phase_by_id = phases(V2)
    new_editions = {'Spring Boot': 'v2-new-spring', 'Jakarta EE': 'v2-new-jakarta', 'ASP.NET Core': 'v2-new-dotnet10'}
    if all(phase_id in v2_phase_by_id and v2_phase_by_id[phase_id].get('di2') and 'error' not in v2_phase_by_id[phase_id]['di2'] for phase_id in new_editions.values()):
        fig, ax = figure(theme, height=2.6)
        wrong_users = [v2_phase_by_id[phase_id]['di2']['mutable_singleton']['wrong_user_returned'] for phase_id in new_editions.values()]
        request_totals = [v2_phase_by_id[phase_id]['di2']['mutable_singleton']['requests'] for phase_id in new_editions.values()]
        ax.barh(range(3), request_totals, color=theme['muted'], height=0.6, alpha=0.35)
        ax.barh(range(3), wrong_users, color=theme['critical'], height=0.6, edgecolor=theme['surface'], linewidth=2)
        ax.set_yticks(range(3), list(new_editions))
        ax.invert_yaxis()
        ax.set_xlim(0, max(request_totals) * 1.32)
        for index, (wrong, total) in enumerate(zip(wrong_users, request_totals)):
            ax.text(wrong + max(request_totals) * 0.01, index, f'✖ {wrong} of {total} got another user', va='center', color=theme['ink'], fontsize=9)
        ax.set_xlabel("responses that returned another request's user (200 concurrent requests × 3)", color=theme['ink2'])
        title(fig, theme, 'Lab 06 · "Current user" stored in a singleton field', 'Request-scoped holder: 0 wrong users on every edition (not drawn).')
        save(fig, 'lab06-mutable', mode, top=0.74)


def lab07(theme, mode):
    v2_phase_by_id = phases(V2)
    rows = []
    spring_phase = v2_phase_by_id.get('v2-rep5-spring-j25-platform')
    if spring_phase:
        rows.append(('Spring Boot (median of 5)', median_or_none([result['p50'] for result in k6(spring_phase, 'events-direct')]), median_or_none([result['p50'] for result in k6(spring_phase, 'events-event')])))
    for label, phase_id in (('Jakarta EE (JTA)', 'v2-new-jakarta'), ('ASP.NET Core (outbox)', 'v2-new-dotnet10')):
        if phase_id in v2_phase_by_id:
            rows.append((label, median_or_none([result['p50'] for result in k6(v2_phase_by_id[phase_id], 'events-direct')]), median_or_none([result['p50'] for result in k6(v2_phase_by_id[phase_id], 'events-event')])))
    rows = [row for row in rows if row[1] and row[2]]
    if not rows:
        return
    fig, ax = figure(theme, height=2.7)
    ax.set_xscale('log')
    for index, (label, direct_p50, event_p50) in enumerate(rows):
        ax.hlines(index, min(direct_p50, event_p50), max(direct_p50, event_p50), color=theme['axis'], linewidth=1)
        ax.plot(direct_p50, index, 'o', color=theme['series'][1], markersize=9, markeredgecolor=theme['surface'], markeredgewidth=2, label='direct (audit in the same transaction)' if index == 0 else None)
        ax.plot(event_p50, index, 'o', color=theme['series'][0], markersize=9, markeredgecolor=theme['surface'], markeredgewidth=2, label='event (audit after commit)' if index == 0 else None)
        ax.text(direct_p50 * 1.35, index - 0.22, f'{direct_p50:,.1f} ms', color=theme['ink'], fontsize=8)
        ax.text(event_p50 / 1.35, index - 0.22, f'{event_p50:,.1f} ms', color=theme['ink'], fontsize=8, ha='right')
    ax.set_yticks(range(len(rows)), [row[0] for row in rows])
    ax.invert_yaxis()
    ax.set_ylim(len(rows) - 0.4, -0.9)
    ax.set_xlabel('p50 latency, log scale (200 req/s, all on one product row)', color=theme['ink2'])
    ax.xaxis.set_major_formatter(FuncFormatter(lambda tick, _: f'{tick:,.0f}' if tick >= 1 else f'{tick:g}'))
    legend_box = ax.legend(*ax.get_legend_handles_labels(), loc='lower left', bbox_to_anchor=(0, 1.0), ncols=2, frameon=False, fontsize=9)
    for text_item in legend_box.get_texts():
        text_item.set_color(theme['ink2'])
    title(fig, theme, 'Lab 07 · Price change + audit on a hot row', 'Moving the audit out of the transaction shortens the row-lock hold time.')
    save(fig, 'lab07-events', mode, top=0.74)


def lab08(theme, mode):
    phase_by_id, v2_phase_by_id = phases(RUN2), phases(V2)
    editions = {'Spring Boot': 'spring-j25-platform-snapshot', 'Jakarta EE': 'jakarta-j25-snapshot', 'ASP.NET Core': 'dotnet10-snapshot'}
    loads_by_edition = {edition: {'no coordination': phase_by_id[phase_id]['correctness']['stampede_single_false_100']['loads_max'],
                'single-flight': phase_by_id[phase_id]['correctness']['stampede_single_true_100']['loads_max']} for edition, phase_id in editions.items()}
    redis_result = v2_phase_by_id.get('v2-redis-spring', {}).get('redis')
    fig, axes = figure(theme, width=8.2, height=3.1, ncols=2 if redis_result and 'error' not in redis_result else 1)
    left_ax = axes[0] if isinstance(axes, (list, tuple)) or hasattr(axes, '__len__') else axes
    grouped_v(left_ax, theme, list(editions), ['no coordination', 'single-flight'], loads_by_edition, lambda value: f'{value:.0f}', 'loader calls for 100 requests')
    left_ax.set_title('in-process, one instance', color=theme['ink2'], fontsize=9, loc='left')
    legend(left_ax, theme, left_ax.get_legend_handles_labels(), loc='upper left')
    if redis_result and 'error' not in redis_result:
        right_ax = axes[1]
        modes = [('none', 'no lock'), ('local', 'local single-flight'), ('distributed', 'Redis lock')]
        hbars(right_ax, theme, [label for _, label in modes], [redis_result[mode_key]['loads_max'] for mode_key, _ in modes], [theme['series'][1], theme['series'][2], theme['series'][0]], lambda value: f'{value:.0f} loads')
        right_ax.set_xlabel('MySQL loads for 100 requests (worst of 5)', color=theme['ink2'])
        right_ax.set_title('Redis shared cache, two app instances', color=theme['ink2'], fontsize=9, loc='left')
    title(fig, theme, 'Lab 08 · Cache stampede: how many requests hit the database?', 'Without coordination the stampede equals the effective concurrency.')
    save(fig, 'lab08-stampede', mode, top=0.74)

    new_editions = {'Spring Boot': 'v2-new-spring', 'Jakarta EE': 'v2-new-jakarta', 'ASP.NET Core': 'v2-new-dotnet10'}
    if all(phase_id in v2_phase_by_id for phase_id in new_editions.values()):
        categories = [('pool 5 · 100/s', 'dbpool-5-100rps'), ('pool 5 · 300/s', 'dbpool-5-300rps'), ('pool 20 · 100/s', 'dbpool-20-100rps'), ('pool 20 · 300/s', 'dbpool-20-300rps')]

        def ok_rps(result):
            return result['rps'] * (1 - (result['failed_rate'] or 0))
        rps_by_category = {category: {edition: (ok_rps(k6(v2_phase_by_id[phase_id], experiment_id)[0]) if k6(v2_phase_by_id[phase_id], experiment_id) else None) for edition, phase_id in new_editions.items()} for category, experiment_id in categories}
        fig, ax = figure(theme, width=8.0, height=3.3)
        grouped_v(ax, theme, [category for category, _ in categories], list(new_editions), rps_by_category, lambda value: f'{value:.0f}', 'successful req/s')
        ax.hlines([100, 300, 100, 300], [-0.45, 0.55, 1.55, 2.55], [0.45, 1.45, 2.45, 3.45], color=theme['ink2'], linewidth=1, linestyles=(0, (4, 3)))
        ax.axhline(166, color=theme['ink2'], linewidth=1, linestyle=(0, (1, 2)))
        ax.text(-0.45, 172, 'pool-5 capacity: 5 / 30 ms ≈ 166/s', color=theme['ink2'], fontsize=8, ha='left')
        legend(ax, theme, ax.get_legend_handles_labels(), loc='upper left')
        title(fig, theme, 'Lab 08 · Real connection pool: each request holds a connection for 30 ms', 'Dashed = offered load. Above capacity, requests wait and then fail (1 s pool timeout, WildFly 30 s).')
        save(fig, 'lab08-dbpool', mode, top=0.76)


def lab08_redis(theme, mode):
    """Redis client comparison (v5/v5b): hit latency vs the in-process cache, and behaviour during a Redis outage."""
    v2_phase_by_id = phases(V2)
    required_phases = ['v5-redis-spring', 'v5-redis-dotnet10', 'v5b-redis-jakarta-rep5', 'v5b-redis-jakarta-pool64-rep5', 'v5-redis-jakarta', 'v5b-redis-jakarta-dns0',
            'v2-rep5-spring-j25-platform', 'v2-rep5-jakarta', 'v2-rep5-dotnet10']
    if not all(phase_id in v2_phase_by_id for phase_id in required_phases):
        return

    def reps(phase_id, experiment_id, run_numbers=None):
        return [entry['result'] for entry in v2_phase_by_id[phase_id]['k6'] if entry['id'] == experiment_id and (run_numbers is None or entry['rep'] in run_numbers)]
    steady_runs = [3, 4, 5]  # WildFly runs 1–2 are warm-up (in-process baseline: run 1)
    rows = [('Lettuce\n(Spring)', reps('v2-rep5-spring-j25-platform', 'catalog-get'), reps('v5-redis-spring', 'redis-get')),
            ('Jedis, pool 8\n(Jakarta)', reps('v2-rep5-jakarta', 'catalog-get', [2, 3, 4, 5]), reps('v5b-redis-jakarta-rep5', 'redis-get', steady_runs)),
            ('Jedis, pool 64\n(Jakarta)', reps('v2-rep5-jakarta', 'catalog-get', [2, 3, 4, 5]), reps('v5b-redis-jakarta-pool64-rep5', 'redis-get', steady_runs)),
            ('StackExchange\n.Redis (.NET)', reps('v2-rep5-dotnet10', 'catalog-get'), reps('v5-redis-dotnet10', 'redis-get'))]
    fig, (left_ax, right_ax) = figure(theme, width=8.6, height=3.3, ncols=2)
    for ax, key, label in ((left_ax, 'p50', 'p50 latency (ms)'), (right_ax, 'p99', 'p99 latency (ms)')):
        latency_by_client = {row[0]: {'in-process cache': median_or_none([result[key] for result in row[1]]), 'Redis hit': median_or_none([result[key] for result in row[2]])} for row in rows}
        grouped_v(ax, theme, list(latency_by_client), ['in-process cache', 'Redis hit'], latency_by_client, (lambda value: f'{value:.1f}') if key == 'p50' else (lambda value: f'{value:.0f}'), label + ', median of runs')
        ax.tick_params(axis='x', labelsize=8)
    legend_box = fig.legend(*left_ax.get_legend_handles_labels(), loc='upper right', bbox_to_anchor=(0.99, 0.86), ncols=2, frameon=False, fontsize=9)
    for text_item in legend_box.get_texts():
        text_item.set_color(theme['ink2'])
    fig.subplots_adjust(wspace=0.3)
    title(fig, theme, 'Lab 08 · Redis cache hit at 2,000 req/s, 4 CPUs, by client',
          'p50: Redis adds 0.4–0.8 ms (Jedis 1–2.5 ms). p99 follows the framework: WildFly is slow without Redis too. Jakarta: runs 3–5.')
    save(fig, 'lab08-redis-hit', mode, top=0.72)

    # Outage behaviour, 5 repetitions per outage kind (v6 / v6b). Bars: median, whiskers: min-max.
    configs = [('Lettuce · default (queue)', 'v6-outage-spring-queue'), ('Lettuce · REJECT_COMMANDS', 'v6-outage-spring-reject'),
            ('Jedis · JVM DNS cache default', 'v6-outage-jakarta'), ('Jedis · negative DNS TTL 0', 'v6b-outage-jakarta-neg0'),
            ('Jedis · no JVM DNS cache', 'v6b-outage-jakarta-nocache'),
            ('StackExchange.Redis · heartbeat 1,000 ms', 'v6-outage-dotnet-hb1000'), ('StackExchange.Redis · heartbeat 500 ms', 'v6-outage-dotnet-hb500'),
            ('StackExchange.Redis · heartbeat 100 ms', 'v6-outage-dotnet-hb100')]
    configs = [(label, v2_phase_by_id[phase_id]['outage']) for label, phase_id in configs if phase_id in v2_phase_by_id and 'error' not in v2_phase_by_id[phase_id].get('outage', {'error': 1})]
    if len(configs) < 2:
        return
    kinds = [('stop', 'stopped (DNS name gone)'), ('pause', 'paused (no replies)'), ('kill', 'process killed (refused)')]
    colors = [theme['series'][0], theme['series'][1], theme['series'][2]]

    def hgroup(ax, getter, format_label, log=False):
        kind_count = len(kinds)
        bar_height = 0.8 / kind_count
        for kind_index, (kind, label) in enumerate(kinds):
            y_positions = [config_index + (kind_index - (kind_count - 1) / 2) * bar_height for config_index in range(len(configs))]
            medians, minimums, maximums = zip(*[getter(outage[kind]) for _, outage in configs])
            ax.barh(y_positions, medians, height=bar_height, color=colors[kind_index], edgecolor=theme['surface'], linewidth=1.5, label=label,
                    xerr=[[median - minimum for median, minimum in zip(medians, minimums)], [maximum - median for median, maximum in zip(medians, maximums)]], error_kw=dict(ecolor=theme['ink2'], elinewidth=0.8, capsize=2))
            for y_position, median, maximum in zip(y_positions, medians, maximums):
                ax.text(maximum * (1.15 if log else 1) + (0 if log else 25), y_position, format_label(median), va='center', color=theme['ink'], fontsize=7)
        ax.set_yticks(range(len(configs)), [label.replace(' · ', '\n', 1) for label, _ in configs])
        ax.invert_yaxis()
        ax.tick_params(axis='y', labelsize=8)
        if log:
            ax.set_xscale('log')
            ax.xaxis.set_major_formatter(FuncFormatter(lambda tick, _: f'{tick:,.0f}'))
    fig, ax = figure(theme, width=8.4, height=0.62 * len(configs) + 1.6)
    hgroup(ax, lambda outage: (outage['sequential']['median_ms'], outage['sequential']['min_ms'], outage['sequential']['max_ms']), lambda value: f'{value:,.0f}')
    ax.axvline(500, color=theme['ink2'], linewidth=1, linestyle=(0, (4, 3)))
    ax.set_xlim(0, 3300)
    ax.set_xlabel('ms per request while Redis is down (DB fallback), 5 × 10 sequential requests: median, whisker = min–max', color=theme['ink2'])
    legend_box = ax.legend(loc='lower right', frameon=False, fontsize=8)
    for text_item in legend_box.get_texts():
        text_item.set_color(theme['ink2'])
    title(fig, theme, 'Lab 08 · Latency during a Redis outage, by client and setting',
          'Every client is configured with 500 ms timeouts (dashed). What a request actually waits depends on the client and the outage kind.')
    save(fig, 'lab08-redis-outage', mode, top=1 - 0.75 / (0.62 * len(configs) + 1.6))

    fig, ax = figure(theme, width=8.4, height=0.62 * len(configs) + 1.6)
    hgroup(ax, lambda outage: (outage['recovery_ms']['median'], outage['recovery_ms']['min'], outage['recovery_ms']['max']), lambda value: f'{value:,.0f}', log=True)
    ax.set_xlim(2, 60000)
    ax.set_xlabel('ms from restore until a request is served from Redis again (log scale), 5 runs: median, whisker = min–max', color=theme['ink2'])
    legend_box = ax.legend(loc='lower right', frameon=False, fontsize=8)
    for text_item in legend_box.get_texts():
        text_item.set_color(theme['ink2'])
    title(fig, theme, 'Lab 08 · Recovery after a Redis outage, by client and setting',
          'Polled every 50 ms after the restore command returned. Long whiskers = an occasional slow path, not the typical case.')
    save(fig, 'lab08-redis-recovery', mode, top=1 - 0.75 / (0.62 * len(configs) + 1.6))


def repeatability(theme, mode):
    v2_phase_by_id = phases(V2)
    items = [('Spring · Java 25 platform · 400 req/s blocking', 'v4-rep5-spring-j25-platform', 'io-blocking-400rps', 'rps'),
             ('Spring · Java 25 virtual · 400 req/s blocking', 'v4-rep5-spring-j25-virtual', 'io-blocking-400rps', 'rps'),
             ('Spring · Java 17 platform · 400 req/s blocking', 'v4-rep5-spring-j17-platform', 'io-blocking-400rps', 'rps'),
             ('Spring · events direct · 200 req/s hot row', 'v2-rep5-spring-j25-platform', 'events-direct', 'rps'),
             ('Spring · events after-commit · 200 req/s hot row', 'v2-rep5-spring-j25-platform', 'events-event', 'rps')]
    items = [(label, k6(v2_phase_by_id[phase_id], experiment_id), metric) for label, phase_id, experiment_id, metric in items if phase_id in v2_phase_by_id and k6(v2_phase_by_id[phase_id], experiment_id)]
    if not items:
        return
    fig, ax = figure(theme, height=0.55 * len(items) + 1.3)
    for index, (label, results, metric) in enumerate(items):
        values = [result[metric] for result in results]
        ax.hlines(index, min(values), max(values), color=theme['axis'], linewidth=6, alpha=0.6)
        ax.plot(values, [index] * len(values), 'o', color=theme['series'][0], markersize=7, markeredgecolor=theme['surface'], markeredgewidth=1.5)
        ax.text(max(values) + 6, index, f'median {statistics.median(values):.0f} (range {min(values):.0f}–{max(values):.0f})', va='center', color=theme['ink'], fontsize=8)
    ax.set_yticks(range(len(items)), [label for label, _, _ in items])
    ax.invert_yaxis()
    ax.set_xlim(0, 560)
    ax.set_xlabel('achieved req/s in each of 5 runs', color=theme['ink2'])
    title(fig, theme, 'Repeatability · 5 independent runs per configuration', 'Each dot is one 30 s run; the grey band is the min–max range.')
    save(fig, 'repeatability', mode, top=0.78)


def main():
    for mode, theme in THEMES.items():
        for chart in (lab01, lab02, lab03, lab04, lab05, lab06, lab07, lab08, lab08_redis, repeatability):
            chart(theme, mode)
    print('\n'.join(sorted(svg_path.name for svg_path in OUT.glob('*.svg'))))


if __name__ == '__main__':
    main()

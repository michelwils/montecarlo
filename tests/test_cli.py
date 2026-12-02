import io
import re
from datetime import date, timedelta
from pathlib import Path

import pytest

from montecarlo.cli import (
    _ConfigArgumentParser,
    _ensure_utf8_streams,
    build_parser,
    compute_target_score,
    main,
    resolve_data_file,
    resolve_start_date,
    resolve_weeks,
    resolve_window,
)
from montecarlo.constants import SCORES
from montecarlo.strings import CHART_STRINGS

REPO_ROOT = Path(__file__).resolve().parent.parent
SAMPLE_KANBAN_CSV = str(REPO_ROOT / "exemples" / "kanban_zone.csv")
EN = CHART_STRINGS["en"]


class TestEnsureUtf8Streams:
    def test_reconfigures_stdout_and_stderr_to_utf8(self, monkeypatch):
        fake_out = io.TextIOWrapper(io.BytesIO(), encoding="cp1252")
        fake_err = io.TextIOWrapper(io.BytesIO(), encoding="cp1252")
        monkeypatch.setattr("sys.stdout", fake_out)
        monkeypatch.setattr("sys.stderr", fake_err)

        _ensure_utf8_streams()

        assert fake_out.encoding.lower() == "utf-8"
        assert fake_err.encoding.lower() == "utf-8"

    def test_emoji_no_longer_raises_on_a_legacy_encoding(self, monkeypatch):
        # Reproduces the crash this fix addresses: printing status emoji
        # (📋 🔄 🎯 ⚠️ ✅) to a stream whose native encoding can't
        # represent them used to raise UnicodeEncodeError.
        fake_out = io.TextIOWrapper(io.BytesIO(), encoding="cp1252")
        monkeypatch.setattr("sys.stdout", fake_out)
        monkeypatch.setattr("sys.stderr", io.TextIOWrapper(io.BytesIO(), encoding="cp1252"))

        _ensure_utf8_streams()
        print("📋 Configuration")  # must not raise
        fake_out.flush()

    def test_tolerates_streams_without_reconfigure(self, monkeypatch):
        class NoReconfigure:
            pass

        monkeypatch.setattr("sys.stdout", NoReconfigure())
        monkeypatch.setattr("sys.stderr", NoReconfigure())
        _ensure_utf8_streams()  # must not raise


class TestBuildParser:
    def test_exclude_periods_defaults_to_none(self):
        assert build_parser().parse_args([]).exclude_periods is None

    def test_exclude_periods_accepts_multiple_ranges(self):
        args = build_parser().parse_args([
            "--exclude-periods", "2026-07-20:2026-08-02", "2026-09-07:2026-09-13",
        ])
        assert args.exclude_periods == [
            (date(2026, 7, 20), date(2026, 8, 2)),
            (date(2026, 9, 7), date(2026, 9, 13)),
        ]

    @pytest.mark.parametrize("period", [
        "2026-01-05", "bad:dates", "2026-02-30:2026-03-01",
        "2026-02-01:2026-01-01", "20260101:20260102",
        "2026-01-01:2026-01-02:2026-01-03",
    ])
    def test_exclude_periods_rejects_invalid_ranges(self, period, capsys):
        with pytest.raises(SystemExit) as error:
            build_parser().parse_args(["--exclude-periods", period])
        assert error.value.code == 2
        assert "--exclude-periods" in capsys.readouterr().err

    def test_exclude_periods_from_config(self, tmp_path):
        config = tmp_path / "periods.conf"
        config.write_text("--exclude-periods 2026-01-05:2026-01-05\n", encoding="utf-8")
        args = build_parser().parse_args([f"@{config}"])
        assert args.exclude_periods == [(date(2026, 1, 5), date(2026, 1, 5))]

    def test_weeks_defaults_to_none(self):
        args = build_parser().parse_args([])
        assert args.weeks is None

    def test_certainties_default_to_80(self):
        args = build_parser().parse_args([])
        assert args.certainties == [80]

    def test_parses_tiny_and_window_options(self):
        args = build_parser().parse_args([
            "-t", "3", "-w", "8", "--window-start", "2026-01-01", "--window-end", "2026-03-31",
        ])
        assert args.tiny == 3
        assert args.weeks == 8
        assert args.window_start == "2026-01-01"
        assert args.window_end == "2026-03-31"

    def test_output_prefix_defaults_to_none(self):
        args = build_parser().parse_args([])
        assert args.output_prefix is None

    def test_configs_defaults_to_none(self):
        args = build_parser().parse_args([])
        assert args.configs is None

    def test_configs_accepts_multiple_files(self):
        args = build_parser().parse_args(["--configs", "a.conf", "b.conf", "--lang", "fr"])
        assert args.configs == ["a.conf", "b.conf"]
        assert args.lang == "fr"

    def test_uniform_size_defaults_to_none(self):
        args = build_parser().parse_args([])
        assert args.uniform_size is None

    def test_uniform_size_parses_as_float(self):
        args = build_parser().parse_args(["-U", "1"])
        assert args.uniform_size == 1.0


class TestForecastExcludePeriods:
    @pytest.mark.parametrize("source", ["csv", "api", "txt"])
    def test_forecast_filters_history_and_forwards_periods(self, source, tmp_path, kanban_csv, monkeypatch):
        from montecarlo.simulation import weekly_samples

        latest = date(2026, 1, 19)
        expected_target = 1.0
        if source == "api":
            cards = [
                {"doneAt": f"2026-01-{day:02d}", "columnState": "Done",
                 "customFields": [{"label": "Size", "value": size}]}
                for day, size in [(5, "Small"), (12, "Medium"), (19, "Large")]
            ]
            cards.append({"columnState": "Start", "customFields": [{"label": "Size", "value": "Large"}]})
            monkeypatch.setattr("montecarlo.cli.fetch_cards", lambda *args, **kwargs: cards)
            source_flags = ["--board", "test-board", "--api-key", "test-key", "--include-todo"]
            expected_target = 6.0
        elif source == "txt":
            path = tmp_path / "throughput.txt"
            path.write_text("1,3,5", encoding="utf-8")
            latest = date.today() - timedelta(days=date.today().weekday(), weeks=1)
            source_flags = ["-f", str(path)]
        else:
            path = kanban_csv([("2026-01-05", "Small"), ("2026-01-12", "Medium"), ("2026-01-19", "Large")])
            source_flags = ["-f", path]

        captured = {}

        def capture_samples(weekly):
            captured["history"] = weekly
            return weekly_samples(weekly)

        def capture_chart(*args, **kwargs):
            captured["target"] = args[2]
            captured["periods"] = kwargs["exclude_periods"]

        monkeypatch.setattr("montecarlo.cli.weekly_samples", capture_samples)
        monkeypatch.setattr("montecarlo.cli.make_charts", capture_chart)
        monkeypatch.setattr("sys.argv", [
            "monte_carlo.py", *source_flags, "-p", "1", "-w", "2", "-W", "2", "-n", "100",
            "--exclude-periods", f"{latest}:{latest}",
        ])
        main()
        assert captured["history"] == {latest - timedelta(weeks=1): 3.0}
        assert captured["periods"] == [(latest, latest)]
        assert captured["target"] == expected_target

    def test_excluding_all_history_exits_cleanly(self, kanban_csv, monkeypatch, capsys):
        path = kanban_csv([("2026-01-05", "Small")])
        monkeypatch.setattr("sys.argv", [
            "monte_carlo.py", "-f", path, "-p", "1", "-w", "1",
            "--exclude-periods", "2026-01-05:2026-01-05",
        ])
        with pytest.raises(SystemExit) as error:
            main()
        assert error.value.code == 1
        assert EN["console_could_not_load"] in capsys.readouterr().err


class TestConfigArgumentParser:
    def setup_method(self):
        self.parser = build_parser()
        assert isinstance(self.parser, _ConfigArgumentParser)

    def test_shared_template_parses_and_documents_every_option(self):
        template = REPO_ROOT / "exemples" / "run.conf"
        args = self.parser.parse_args([f"@{template}"])
        assert args.file == "exemples/kanban_zone.csv"
        assert args.weeks == 10
        assert args.target_date is None
        assert compute_target_score(args) > 0
        documented = {
            line.lstrip("# ").split()[0]
            for line in template.read_text(encoding="utf-8").splitlines()
            if line.lstrip("# ").startswith("--")
        }
        options = {
            option for action in self.parser._actions
            for option in action.option_strings if option.startswith("--")
        }
        assert options <= documented

    def test_blank_and_comment_lines_are_ignored(self):
        assert self.parser.convert_arg_line_to_args("") == []
        assert self.parser.convert_arg_line_to_args("   ") == []
        assert self.parser.convert_arg_line_to_args("# a comment") == []

    def test_flag_and_value_on_one_line(self):
        assert self.parser.convert_arg_line_to_args("-m 5") == ["-m", "5"]
        assert self.parser.convert_arg_line_to_args("--lang fr") == ["--lang", "fr"]

    def test_bare_flag_with_no_value(self):
        assert self.parser.convert_arg_line_to_args("--formats") == ["--formats"]

    def test_multi_value_option_splits_into_separate_tokens(self):
        assert self.parser.convert_arg_line_to_args("-c 80 90 95") == ["-c", "80", "90", "95"]

    def test_quoted_value_with_spaces_stays_one_token(self):
        assert self.parser.convert_arg_line_to_args(
            '-D "My subtitle here"'
        ) == ["-D", "My subtitle here"]

    def test_windows_backslash_path_is_preserved(self):
        # Regression guard: shlex.split() would treat backslashes as
        # escape characters and mangle a pasted Windows path (e.g.
        # "C:\Users\x\file.csv" -> "C:Usersxfile.csv"). This parser
        # must not do that.
        line = r"-f C:\Users\test\data\kanban_zone.csv"
        assert self.parser.convert_arg_line_to_args(line) == [
            "-f", r"C:\Users\test\data\kanban_zone.csv",
        ]

    def test_path_with_spaces_must_be_quoted(self):
        # A path with spaces splits into multiple tokens if unquoted —
        # same rule as a shell command line. Quoting keeps it together.
        unquoted = self.parser.convert_arg_line_to_args(
            r"-f C:\OneDrive - Team\data.csv"
        )
        assert unquoted != ["-f", r"C:\OneDrive - Team\data.csv"]

        quoted = self.parser.convert_arg_line_to_args(
            '-f "C:\\OneDrive - Team\\data.csv"'
        )
        assert quoted == ["-f", r"C:\OneDrive - Team\data.csv"]

    def test_reads_options_from_an_at_file(self, tmp_path):
        config = tmp_path / "run.conf"
        config.write_text(
            "# a comment\n\n-m 5\n-l 2\n--lang fr\n", encoding="utf-8",
        )
        args = self.parser.parse_args([f"@{config}", "-w", "8"])
        assert args.medium == 5
        assert args.large == 2
        assert args.lang == "fr"
        assert args.weeks == 8

    def test_command_line_overrides_config_file_value(self, tmp_path):
        config = tmp_path / "run.conf"
        config.write_text("-m 5\n-w 4\n", encoding="utf-8")
        args = self.parser.parse_args([f"@{config}", "-w", "9"])
        assert args.weeks == 9  # the later, explicit -w wins


class TestComputeTargetScore:
    def test_sums_weighted_items_and_direct_points(self):
        args = build_parser().parse_args([
            "-w", "1", "-t", "2", "-s", "1", "-m", "1", "-l", "1", "-x", "1", "-p", "3",
        ])
        # 2*0.5 + 1*1 + 1*3 + 1*5 + 1*8 + 3 direct = 21
        assert compute_target_score(args) == 21.0

    def test_zero_when_nothing_requested(self):
        args = build_parser().parse_args(["-w", "1"])
        assert compute_target_score(args) == 0.0


class TestResolveWindow:
    def test_returns_none_none_when_unset(self):
        parser = build_parser()
        assert resolve_window(parser.parse_args(["-w", "1"]), parser) == (None, None)

    def test_parses_a_valid_range(self):
        parser = build_parser()
        args = parser.parse_args([
            "-w", "1", "--window-start", "2026-01-01", "--window-end", "2026-01-31",
        ])
        assert resolve_window(args, parser) == (date(2026, 1, 1), date(2026, 1, 31))

    def test_window_and_window_start_together_exits(self):
        parser = build_parser()
        args = parser.parse_args([
            "-w", "1", "-W", "4",
            "--window-start", "2026-01-01", "--window-end", "2026-01-31",
        ])
        with pytest.raises(SystemExit):
            resolve_window(args, parser)

    def test_start_without_end_defaults_end_to_none(self):
        parser = build_parser()
        args = parser.parse_args(["-w", "1", "--window-start", "2026-01-01"])
        assert resolve_window(args, parser) == (date(2026, 1, 1), None)

    def test_end_without_start_defaults_start_to_none(self):
        parser = build_parser()
        args = parser.parse_args(["-w", "1", "--window-end", "2026-01-31"])
        assert resolve_window(args, parser) == (None, date(2026, 1, 31))

    def test_invalid_date_format_exits(self):
        parser = build_parser()
        args = parser.parse_args([
            "-w", "1", "--window-start", "nope", "--window-end", "2026-01-31",
        ])
        with pytest.raises(SystemExit):
            resolve_window(args, parser)

    def test_end_before_start_exits(self):
        parser = build_parser()
        args = parser.parse_args([
            "-w", "1", "--window-start", "2026-02-01", "--window-end", "2026-01-01",
        ])
        with pytest.raises(SystemExit):
            resolve_window(args, parser)


class TestResolveWeeks:
    def test_uses_weeks_directly_when_no_target_date(self):
        parser = build_parser()
        args = parser.parse_args(["-w", "7"])
        assert resolve_weeks(args, parser, date(2026, 1, 5)) == (7, None, 35)

    @pytest.mark.parametrize("start,target,weeks,workdays", [
        ("2026-01-05", "2026-01-16", 2, 10),   # Mon -> Fri: two full weeks
        ("2026-01-05", "2026-01-18", 2, 10),   # ... the weekend adds nothing
        ("2026-01-05", "2026-01-20", 3, 12),   # a partial week rounds up
        ("2026-12-02", "2026-12-18", 3, 13),   # mid-week start: 2.6 weeks
    ])
    def test_counts_the_workdays_up_to_the_target_date(self, start, target, weeks, workdays):
        parser = build_parser()
        args = parser.parse_args(["--target-date", target])
        assert resolve_weeks(args, parser, date.fromisoformat(start)) == (
            weeks, date.fromisoformat(target), workdays,
        )

    def test_target_date_on_start_date_is_rejected(self):
        parser = build_parser()
        args = parser.parse_args(["--target-date", "2026-01-05"])
        with pytest.raises(SystemExit):
            resolve_weeks(args, parser, date(2026, 1, 5))

    def test_target_date_before_start_date_is_rejected(self):
        parser = build_parser()
        args = parser.parse_args(["--target-date", "2026-01-01"])
        with pytest.raises(SystemExit):
            resolve_weeks(args, parser, date(2026, 1, 5))

    def test_invalid_target_date_format_is_rejected(self):
        parser = build_parser()
        args = parser.parse_args(["--target-date", "not-a-date"])
        with pytest.raises(SystemExit):
            resolve_weeks(args, parser, date(2026, 1, 5))


class TestResolveDataFile:
    def test_returns_explicit_file_when_it_exists(self):
        args = build_parser().parse_args(["-w", "1", "-f", SAMPLE_KANBAN_CSV])
        assert resolve_data_file(args, EN) == (SAMPLE_KANBAN_CSV, None)

    def test_explicit_missing_file_exits(self):
        args = build_parser().parse_args(["-w", "1", "-f", "does/not/exist.csv"])
        with pytest.raises(SystemExit):
            resolve_data_file(args, EN)

    def test_board_and_file_together_exits(self, monkeypatch):
        monkeypatch.delenv("KANBAN_ZONE_API_KEY", raising=False)
        args = build_parser().parse_args([
            "-w", "1", "-f", SAMPLE_KANBAN_CSV, "--board", "abc123", "--api-key", "k",
        ])
        with pytest.raises(SystemExit):
            resolve_data_file(args, EN)

    def test_board_without_api_key_exits(self, monkeypatch):
        monkeypatch.delenv("KANBAN_ZONE_API_KEY", raising=False)
        args = build_parser().parse_args(["-w", "1", "--board", "abc123"])
        with pytest.raises(SystemExit):
            resolve_data_file(args, EN)

    def test_board_fetches_and_writes_temp_csv(self, monkeypatch, tmp_path):
        fake_path = str(tmp_path / "fetched.csv")
        fake_path_file = Path(fake_path)
        fake_path_file.write_text("Done At\n", encoding="utf-8")

        captured = {}

        def fake_fetch_cards(board, api_key, include_archived=False):
            captured["board"] = board
            captured["api_key"] = api_key
            captured["include_archived"] = include_archived
            return ["card1"]

        monkeypatch.setattr("montecarlo.cli.fetch_cards", fake_fetch_cards)
        monkeypatch.setattr("montecarlo.cli.write_cards_as_csv", lambda cards: fake_path)

        args = build_parser().parse_args([
            "-w", "1", "--board", "abc123", "--api-key", "my-key", "--include-archived",
        ])
        result = resolve_data_file(args, EN)

        assert result == (fake_path, ["card1"])
        assert captured == {"board": "abc123", "api_key": "my-key", "include_archived": True}

    def test_board_uses_env_var_when_no_explicit_key(self, monkeypatch, tmp_path):
        monkeypatch.setenv("KANBAN_ZONE_API_KEY", "env-key")
        captured = {}
        monkeypatch.setattr(
            "montecarlo.cli.fetch_cards",
            lambda board, api_key, include_archived=False: captured.update(api_key=api_key) or [],
        )
        monkeypatch.setattr("montecarlo.cli.write_cards_as_csv", lambda cards: str(tmp_path / "x.csv"))
        (tmp_path / "x.csv").write_text("Done At\n", encoding="utf-8")

        args = build_parser().parse_args(["-w", "1", "--board", "abc123"])
        resolve_data_file(args, EN)
        assert captured["api_key"] == "env-key"

    def test_board_api_error_exits(self, monkeypatch):
        from montecarlo.kanbanzone_api import KanbanZoneAPIError

        def raise_error(board, api_key, include_archived=False):
            raise KanbanZoneAPIError("boom")

        monkeypatch.setattr("montecarlo.cli.fetch_cards", raise_error)
        args = build_parser().parse_args(["-w", "1", "--board", "abc123", "--api-key", "k"])
        with pytest.raises(SystemExit):
            resolve_data_file(args, EN)


    @pytest.mark.parametrize("flags,expected_count", [
        (["--owners", "ALICE"], 3),
        (["--xowners", "Bob"], 2),
        (["--owners", "Alice", "Bob", "--xowners", "Bob"], 2),
        (["--owners", "Nobody", "--xowners", "Alice", "Bob"], 1),
    ])
    @pytest.mark.parametrize("unowned", [
        {}, {"owners": None}, {"owners": []}, {"owners": {}},
        {"owner": ""}, {"members": " "},
    ])
    def test_owner_filters_apply_to_api_history_and_targets(self, monkeypatch, flags, expected_count, unowned):
        from montecarlo.kanbanzone_api import compute_board_target
        from montecarlo.loaders import OwnerFilter, load_throughput_auto

        cards = [
            {
                "owners": owners,
                "doneAt": "2026-03-16T10:00:00Z",
                "columnState": "Start",
                "customFields": [{"label": "Size", "value": "Small"}],
            }
            for owners in [[{"name": "Alice"}], ["Alice", "Bob"], ["Bob"]]
        ]
        cards.append({
            "doneAt": "2026-03-16T10:00:00Z",
            "columnState": "Start",
            "customFields": [{"label": "Size", "value": "Small"}],
            **unowned,
        })
        monkeypatch.setattr("montecarlo.cli.fetch_cards", lambda *args, **kwargs: cards)
        args = build_parser().parse_args(["--board", "abc123", "--api-key", "test-key", *flags])
        path, filtered = resolve_data_file(args, EN)
        try:
            assert len(filtered) == expected_count
            weekly = load_throughput_auto(path, None, owner_filter=OwnerFilter(args.owners, args.xowners))
            assert list(weekly.values()) == [float(expected_count)]
            assert compute_board_target(filtered, True, False)["todo"] == (float(expected_count), expected_count, 0)
        finally:
            Path(path).unlink()


class TestResolveStartDate:
    def test_defaults_to_next_monday(self):
        args = build_parser().parse_args(["-w", "1"])
        assert resolve_start_date(args, EN).weekday() == 0

    @pytest.mark.parametrize("flags,today,expected", [
        (["-e", "2026-12-18"], date(2026, 12, 2), date(2026, 12, 2)),   # Wednesday: today
        (["-e", "2026-12-18"], date(2026, 12, 5), date(2026, 12, 7)),   # Saturday: Monday
        (["-e", "2026-12-18"], date(2026, 12, 7), date(2026, 12, 7)),   # Monday: today
        (["-w", "2"], date(2026, 12, 2), date(2026, 12, 7)),            # whole weeks: next Monday
        (["-e", "2026-12-18", "-w", "2"], date(2026, 12, 2), date(2026, 12, 7)),  # -w wins
    ])
    def test_target_date_starts_today(self, flags, today, expected):
        args = build_parser().parse_args(flags)
        assert resolve_start_date(args, EN, today=today) == expected

    def test_parses_explicit_date(self):
        args = build_parser().parse_args(["-w", "1", "-d", "2026-03-20"])
        assert resolve_start_date(args, EN) == date(2026, 3, 20)

    def test_invalid_date_exits(self):
        args = build_parser().parse_args(["-w", "1", "-d", "not-a-date"])
        with pytest.raises(SystemExit):
            resolve_start_date(args, EN)


class TestMainValidation:
    def test_no_target_prints_help_and_exits(self, monkeypatch, capsys):
        monkeypatch.setattr("sys.argv", ["monte_carlo.py", "-w", "5"])
        with pytest.raises(SystemExit) as exc:
            main()
        assert exc.value.code == 1
        assert "usage" in capsys.readouterr().out.lower()

    def test_no_weeks_and_no_target_date_prints_help_and_exits(self, monkeypatch, capsys):
        monkeypatch.setattr("sys.argv", ["monte_carlo.py", "-s", "5"])
        with pytest.raises(SystemExit) as exc:
            main()
        assert exc.value.code == 1
        assert "usage" in capsys.readouterr().out.lower()

    @pytest.mark.parametrize("argv,weeks,target_date", [
        (["-w", "8", "--target-date", "2026-12-31"], None, "2026-12-31"),
        (["--target-date", "2026-12-31", "-w", "8"], 8, None),
    ])
    def test_last_of_weeks_and_target_date_wins(self, argv, weeks, target_date):
        args = build_parser().parse_args(argv)
        assert (args.weeks, args.target_date) == (weeks, target_date)

    def test_command_line_target_date_overrides_config_weeks(self):
        args = build_parser().parse_args(
            [f"@{REPO_ROOT / 'exemples' / 'run.conf'}", "--target-date", "2026-12-31"]
        )
        assert (args.weeks, args.target_date) == (None, "2026-12-31")

    def test_unplanned_ratio_of_one_is_rejected(self, monkeypatch):
        monkeypatch.setattr("sys.argv", [
            "monte_carlo.py", "-s", "5", "-w", "8", "-u", "1.0",
        ])
        with pytest.raises(SystemExit) as exc:
            main()
        assert exc.value.code == 2

    def test_negative_unplanned_ratio_is_rejected(self, monkeypatch):
        monkeypatch.setattr("sys.argv", [
            "monte_carlo.py", "-s", "5", "-w", "8", "-u", "-0.1",
        ])
        with pytest.raises(SystemExit) as exc:
            main()
        assert exc.value.code == 2

    def test_window_and_window_start_are_mutually_exclusive(self, monkeypatch):
        monkeypatch.setattr("sys.argv", [
            "monte_carlo.py", "-s", "5", "-w", "8", "-W", "4",
            "--window-start", "2026-01-01", "--window-end", "2026-03-31",
        ])
        with pytest.raises(SystemExit) as exc:
            main()
        assert exc.value.code == 2

    def test_window_start_without_end_runs_through_latest_data(self, tmp_path, monkeypatch, capsys):
        monkeypatch.setattr("sys.argv", [
            "monte_carlo.py",
            "-f", SAMPLE_KANBAN_CSV,
            "-s", "5", "-w", "8",
            "--window-start", "2026-01-01",
            "-n", "200",
            "-o", str(tmp_path),
        ])
        main()
        out = capsys.readouterr().out
        assert "2026-01-01 onward" in out

    def test_invalid_window_start_format_rejected(self, monkeypatch):
        monkeypatch.setattr("sys.argv", [
            "monte_carlo.py", "-s", "5", "-w", "8",
            "--window-start", "not-a-date", "--window-end", "2026-03-31",
        ])
        with pytest.raises(SystemExit) as exc:
            main()
        assert exc.value.code == 2

    def test_window_end_before_start_rejected(self, monkeypatch):
        monkeypatch.setattr("sys.argv", [
            "monte_carlo.py", "-s", "5", "-w", "8",
            "--window-start", "2026-03-31", "--window-end", "2026-01-01",
        ])
        with pytest.raises(SystemExit) as exc:
            main()
        assert exc.value.code == 2

    def test_missing_file_exits(self, monkeypatch):
        monkeypatch.setattr("sys.argv", [
            "monte_carlo.py", "-f", "does/not/exist.csv", "-s", "5", "-w", "8",
        ])
        with pytest.raises(SystemExit) as exc:
            main()
        assert exc.value.code == 1

    def test_include_todo_without_board_is_rejected(self, monkeypatch):
        monkeypatch.setattr("sys.argv", [
            "monte_carlo.py", "-f", SAMPLE_KANBAN_CSV, "-w", "8", "--include-todo",
        ])
        with pytest.raises(SystemExit) as exc:
            main()
        assert exc.value.code == 2

    def test_include_backlog_without_board_is_rejected(self, monkeypatch):
        monkeypatch.setattr("sys.argv", [
            "monte_carlo.py", "-f", SAMPLE_KANBAN_CSV, "-w", "8", "--include-backlog",
        ])
        with pytest.raises(SystemExit) as exc:
            main()
        assert exc.value.code == 2

    def test_include_wip_without_board_is_rejected(self, monkeypatch):
        monkeypatch.setattr("sys.argv", [
            "monte_carlo.py", "-f", SAMPLE_KANBAN_CSV, "-w", "8", "--include-wip",
        ])
        with pytest.raises(SystemExit) as exc:
            main()
        assert exc.value.code == 2


class TestMainEndToEnd:
    def test_full_run_produces_a_chart(self, tmp_path, monkeypatch, capsys):
        monkeypatch.setattr("sys.argv", [
            "monte_carlo.py",
            "-f", SAMPLE_KANBAN_CSV,
            "-s", "5", "-m", "3", "-w", "10",
            "-n", "200",  # keep the test fast
            "-o", str(tmp_path),
        ])
        main()
        out = capsys.readouterr().out
        assert "Probability of delivering" in out
        assert len(list(tmp_path.glob("*.png"))) == 1

    def test_output_prefix_names_the_chart_file(self, tmp_path, monkeypatch, capsys):
        monkeypatch.setattr("sys.argv", [
            "monte_carlo.py",
            "-f", SAMPLE_KANBAN_CSV,
            "-m", "3", "-w", "8", "-n", "200",
            "-P", "my_prefix",
            "-o", str(tmp_path),
        ])
        main()
        files = list(tmp_path.glob("*.png"))
        assert len(files) == 1
        assert files[0].name.startswith("my_prefix - ")

    def test_default_filename_includes_date_target_and_probability(self, tmp_path, monkeypatch):
        monkeypatch.setattr("sys.argv", [
            "monte_carlo.py",
            "-f", SAMPLE_KANBAN_CSV,
            "-s", "5", "-w", "8", "-n", "200",
            "-o", str(tmp_path),
        ])
        main()
        files = list(tmp_path.glob("*.png"))
        assert len(files) == 1
        assert re.match(
            r"^monte_carlo - livr \d{4}-\d{2}-\d{2} - gen \d{4}-\d{2}-\d{2} \d{2}h\d{2}"
            r" - \d+(\.\d+)? pts - \d+ pct\.png$",
            files[0].name,
        )

    def test_custom_filename_format_is_applied(self, tmp_path, monkeypatch):
        monkeypatch.setattr("sys.argv", [
            "monte_carlo.py",
            "-f", SAMPLE_KANBAN_CSV,
            "-s", "5", "-w", "8", "-n", "200",
            "--filename-format", "{weeks}w_{simulations}sims",
            "-o", str(tmp_path),
        ])
        main()
        files = list(tmp_path.glob("*.png"))
        assert len(files) == 1
        assert files[0].name == "8w_200sims.png"

    def test_unknown_filename_placeholder_is_rejected(self, monkeypatch):
        monkeypatch.setattr("sys.argv", [
            "monte_carlo.py",
            "-f", SAMPLE_KANBAN_CSV,
            "-s", "5", "-w", "8",
            "--filename-format", "{bogus}",
        ])
        with pytest.raises(SystemExit) as exc:
            main()
        assert exc.value.code == 2

    def test_configs_runs_each_file_with_its_own_prefix(self, tmp_path, monkeypatch, capsys):
        config_a = tmp_path / "team_a.conf"
        config_a.write_text(f'-f "{SAMPLE_KANBAN_CSV}"\n-m 3\n-w 8\n', encoding="utf-8")
        config_b = tmp_path / "team_b.conf"
        config_b.write_text(f'-f "{SAMPLE_KANBAN_CSV}"\n-s 4\n-w 6\n', encoding="utf-8")

        out_dir = tmp_path / "out"
        monkeypatch.setattr("sys.argv", [
            "monte_carlo.py",
            "--configs", str(config_a), str(config_b),
            "-n", "200", "--lang", "fr",  # shared flags applied to both runs
            "-o", str(out_dir),
        ])
        main()
        out = capsys.readouterr().out

        # Each run is announced and uses French (the shared flag).
        assert str(config_a) in out
        assert str(config_b) in out
        assert out.count("Exécution de 200 simulations") == 2

        files = sorted(p.name for p in out_dir.glob("*.png"))
        assert len(files) == 2
        assert files[0].startswith("team_a - ")
        assert files[1].startswith("team_b - ")

    def test_configs_with_explicit_prefix_applies_to_all_runs(self, tmp_path, monkeypatch, capsys):
        config_a = tmp_path / "team_a.conf"
        config_a.write_text(f'-f "{SAMPLE_KANBAN_CSV}"\n-m 3\n-w 8\n', encoding="utf-8")
        config_b = tmp_path / "team_b.conf"
        config_b.write_text(f'-f "{SAMPLE_KANBAN_CSV}"\n-s 4\n-w 6\n', encoding="utf-8")

        out_dir = tmp_path / "out"
        monkeypatch.setattr("sys.argv", [
            "monte_carlo.py",
            "--configs", str(config_a), str(config_b),
            "-P", "shared_name", "-n", "200",
            "-o", str(out_dir),
        ])
        main()
        files = sorted(p.name for p in out_dir.glob("*.png"))
        assert len(files) == 2
        assert all(f.startswith("shared_name - ") for f in files)

    def test_runs_from_the_api_and_cleans_up_the_temp_file(self, tmp_path, monkeypatch, capsys):
        cards = [
            {
                "doneAt": f"2026-0{m}-0{d}T10:00:00.000Z",
                "customFields": [{"label": "Envergure", "value": "Moyen"}],
            }
            for m, d in [(1, 5), (2, 2), (3, 2), (4, 6), (5, 4)]
        ]
        monkeypatch.setattr("montecarlo.cli.fetch_cards", lambda *a, **kw: cards)

        written_path = {}

        def fake_write(cards):
            # Use the real row-building logic, but write to our own
            # tracked path so we can assert it gets cleaned up.
            import csv as csvmod
            from montecarlo.kanbanzone_api import cards_to_csv_rows
            path = tmp_path / "board_fetch.csv"
            rows = cards_to_csv_rows(cards)
            with open(path, "w", newline="", encoding="utf-8") as f:
                writer = csvmod.DictWriter(f, fieldnames=["Done At", "Owners", "CF Envergure"])
                writer.writeheader()
                writer.writerows(rows)
            written_path["path"] = str(path)
            return str(path)

        monkeypatch.setattr("montecarlo.cli.write_cards_as_csv", fake_write)

        monkeypatch.setattr("sys.argv", [
            "monte_carlo.py",
            "--board", "abc123", "--api-key", "test-key",
            "-m", "1", "-w", "4", "-n", "200",
            "-o", str(tmp_path),
        ])
        main()
        out = capsys.readouterr().out
        assert "Kanban Zone API (board abc123)" in out
        assert len(list(tmp_path.glob("*.png"))) == 1
        assert not Path(written_path["path"]).exists(), "temp CSV should be deleted after the run"

    def test_include_todo_and_wip_derive_the_target_from_the_board(self, tmp_path, monkeypatch, capsys):
        done_cards = [
            {
                "columnState": "Done",
                "doneAt": f"2026-0{m}-0{d}T10:00:00.000Z",
                "customFields": [{"label": "Envergure", "value": "Moyen"}],
            }
            for m, d in [(1, 5), (2, 2), (3, 2), (4, 6), (5, 4)]
        ]
        not_done_cards = [
            {"columnState": "Backlog", "doneAt": None,
             "customFields": [{"label": "Envergure", "value": "Petit"}]},   # uncommitted pool: ignored
            {"columnState": "Start", "doneAt": None,
             "customFields": [{"label": "Envergure", "value": "Grand"}]},   # todo, 5 pts
            {"columnState": "In Progress", "doneAt": None,
             "customFields": [{"label": "Envergure", "value": "Petit"}]},   # wip, 1 pt
            {"columnState": "Buffer", "doneAt": None,
             "customFields": [{"label": "Envergure", "value": "Petit"}]},   # wip, 1 pt
            {"columnState": "Archive", "doneAt": None,
             "customFields": [{"label": "Envergure", "value": "Très grand"}]},  # ignored
        ]
        cards = done_cards + not_done_cards
        monkeypatch.setattr("montecarlo.cli.fetch_cards", lambda *a, **kw: cards)

        import csv as csvmod
        from montecarlo.kanbanzone_api import cards_to_csv_rows

        def fake_write(cards):
            path = tmp_path / "board_fetch.csv"
            rows = cards_to_csv_rows(cards)
            with open(path, "w", newline="", encoding="utf-8") as f:
                writer = csvmod.DictWriter(f, fieldnames=["Done At", "Owners", "CF Envergure"])
                writer.writeheader()
                writer.writerows(rows)
            return str(path)

        monkeypatch.setattr("montecarlo.cli.write_cards_as_csv", fake_write)

        monkeypatch.setattr("sys.argv", [
            "monte_carlo.py",
            "--board", "abc123", "--api-key", "test-key",
            "--include-todo", "--include-wip",
            "-w", "4", "-n", "200",
            "-o", str(tmp_path),
        ])
        main()
        out = capsys.readouterr().out
        # todo: 5 (Grand, "Start" only — "Backlog" is excluded); wip: 1 + 1 (Petit) = 2 pts; total 7 pts
        # Board cards are shown once, in the size mix — not repeated as point totals.
        assert "7 pts  (0×X-Small + 2×Small + 0×Medium + 1×Large + 0×X-Large)\n" in out
        assert "pts To Do" not in out and "pts WIP" not in out
        assert len(list(tmp_path.glob("*.png"))) == 1

    def test_target_summary_combines_manual_and_board_sizes(self, monkeypatch, capsys):
        cards = [
            {"columnState": "Start", "customFields": [{"label": "Size", "value": size}]}
            for size in ["X-Small", "Small", "Medium", "Large", "X-Large"]
        ]
        cards.extend([
            {"columnState": "Done", "doneAt": "2026-01-05",
             "customFields": [{"label": "Size", "value": "Small"}]},
            {"columnState": "In Progress",
             "customFields": [{"label": "Size", "value": "Medium"}]},
            {"columnState": "Backlog",
             "customFields": [{"label": "Size", "value": "Small"}]},
            {"columnState": "Start", "customFields": []},
            {"columnState": "Start", "archivedAt": "2026-01-01",
             "customFields": [{"label": "Size", "value": "Large"}]},
        ])
        monkeypatch.setattr("montecarlo.cli.fetch_cards", lambda *args, **kwargs: cards)
        monkeypatch.setattr("montecarlo.cli.make_charts", lambda *args, **kwargs: None)
        monkeypatch.setattr("sys.argv", [
            "monte_carlo.py", "--board", "test-board", "--api-key", "test-key",
            "--include-todo", "--include-wip", "--include-backlog",
            "-t", "1", "-s", "2", "-m", "1", "-l", "1", "-x", "1", "-p", "4",
            "-w", "4", "-n", "100",
        ])
        main()
        out = capsys.readouterr().out
        assert (
            "44 pts  (2×X-Small + 4×Small + 3×Medium + 2×Large + 2×X-Large + 4 direct pts)\n"
        ) in out

    def test_runs_from_an_at_config_file(self, tmp_path, monkeypatch, capsys):
        config = tmp_path / "run.conf"
        # Quoted because SAMPLE_KANBAN_CSV (an absolute repo path) may
        # itself contain spaces, same as any unquoted value with spaces.
        config.write_text(
            f'-f "{SAMPLE_KANBAN_CSV}"\n'
            "-m 3\n"
            "-w 10\n"
            "-n 200\n",
            encoding="utf-8",
        )
        monkeypatch.setattr("sys.argv", [
            "monte_carlo.py", f"@{config}", "-o", str(tmp_path),
        ])
        main()
        out = capsys.readouterr().out
        assert "Probability of delivering" in out
        assert len(list(tmp_path.glob("*.png"))) == 1

    def test_uniform_size_counts_every_card_equally_on_a_board_with_no_size_field(
        self, tmp_path, monkeypatch, capsys
    ):
        no_size_csv = tmp_path / "no_size.csv"
        no_size_csv.write_text(
            "Done At,Card Title\n"
            "01-05-2026 09:00,Task A\n"
            "01-06-2026 09:00,Task B\n"
            "01-12-2026 09:00,Task C\n",
            encoding="utf-8",
        )
        monkeypatch.setattr("sys.argv", [
            "monte_carlo.py",
            "-f", str(no_size_csv),
            "-U", "1", "-m", "2", "-w", "4",
            "-n", "200",
            "-o", str(tmp_path),
        ])
        main()
        out = capsys.readouterr().out
        label_width = 14  # must match montecarlo.cli's console label column width
        assert f"{EN['param_uniform_size']:<{label_width}}: 1 pts" in out
        assert "[kanban_zone]" in out
        assert len(list(tmp_path.glob("*.png"))) == 1

    def test_target_date_derives_weeks_and_shows_in_summary(self, tmp_path, monkeypatch, capsys):
        monkeypatch.setattr("sys.argv", [
            "monte_carlo.py",
            "-f", SAMPLE_KANBAN_CSV,
            "-m", "3", "-d", "2026-01-05", "--target-date", "2026-01-16",
            "-n", "200",
            "-o", str(tmp_path),
        ])
        main()
        out = capsys.readouterr().out
        label_width = 14  # must match montecarlo.cli's console label column width
        assert f"{EN['param_duration']:<{label_width}}: 2 weeks (until 2026-01-16)" in out
        assert "2026-01-05 (Monday)" in out
        assert len(list(tmp_path.glob("*.png"))) == 1

    def test_unplanned_ratio_shown_and_lowers_probability(self, tmp_path, monkeypatch, capsys):
        common_args = [
            "monte_carlo.py",
            "-f", SAMPLE_KANBAN_CSV,
            "-m", "8", "-w", "6",
            "-n", "500",
        ]

        label_width = 14  # must match montecarlo.cli's console label column width

        monkeypatch.setattr("sys.argv", common_args + ["-o", str(tmp_path / "baseline")])
        main()
        baseline_out = capsys.readouterr().out
        assert f"{EN['param_unplanned']:<{label_width}}: {EN['none_val']}" in baseline_out

        monkeypatch.setattr(
            "sys.argv", common_args + ["-u", "0.4", "-o", str(tmp_path / "discounted")]
        )
        main()
        discounted_out = capsys.readouterr().out
        assert f"{EN['param_unplanned']:<{label_width}}: 40%" in discounted_out

        def probability(out: str) -> float:
            line = next(l for l in out.splitlines() if "Probability of delivering" in l)
            return float(line.split(":")[-1].strip().rstrip("%"))

        assert probability(discounted_out) <= probability(baseline_out)

    def test_formats_flag_lists_loaders_and_exits_cleanly(self, monkeypatch, capsys):
        monkeypatch.setattr("sys.argv", ["monte_carlo.py", "--formats"])
        with pytest.raises(SystemExit) as exc:
            main()
        assert exc.value.code == 0
        assert "kanban_zone" in capsys.readouterr().out

    def test_french_console_output_is_translated(self, tmp_path, monkeypatch, capsys):
        """
        Regression test: the console summary used to be hardcoded in
        English regardless of --lang, and its history-window line had
        the same "{start} to {end}" bug fixed on the chart panel.
        """
        monkeypatch.setattr("sys.argv", [
            "monte_carlo.py",
            "-f", SAMPLE_KANBAN_CSV,
            "-s", "5", "-w", "8",
            "--window-start", "2026-01-01", "--window-end", "2026-03-31",
            "-n", "200",
            "--lang", "fr",
            "-o", str(tmp_path),
        ])
        main()
        out = capsys.readouterr().out
        assert "Probabilité de livrer" in out
        assert "2026-01-01 au 2026-03-31" in out
        assert " to " not in out


class TestOwnerFilterReporting:
    def _board(self, monkeypatch, cards, *flags):
        monkeypatch.setattr("montecarlo.cli.fetch_cards", lambda *args, **kwargs: cards)
        monkeypatch.setattr("montecarlo.cli.make_charts", lambda *args, **kwargs: None)
        monkeypatch.setattr("sys.argv", [
            "monte_carlo.py", "--board", "b", "--api-key", "k", "-p", "1", "-w", "2",
            "-n", "50", *flags,
        ])
        main()

    CARDS = [
        {"owner": "sebastien.verreault.1@ulaval.ca", "doneAt": "2026-03-16T10:00:00Z",
         "customFields": [{"label": "Size", "value": "Small"}]},
        {"owner": "laurie.harvey@fsaa.ulaval.ca", "doneAt": "2026-03-16T10:00:00Z",
         "customFields": [{"label": "Size", "value": "Medium"}]},
    ]

    def test_full_name_matches_an_api_email(self, monkeypatch, capsys):
        self._board(monkeypatch, self.CARDS, "--owners", "Sébastien Verreault")
        captured = capsys.readouterr()
        assert "1.0 pts/wk." in captured.out
        assert "matches no card owner" not in captured.err

    def test_other_owners_later_cards_extend_the_history_with_zeros(self, monkeypatch, capsys):
        cards = self.CARDS + [
            {"owner": "laurie.harvey@fsaa.ulaval.ca", "doneAt": "2026-03-30T10:00:00Z",
             "customFields": [{"label": "Size", "value": "Medium"}]},
        ]
        self._board(monkeypatch, cards, "--owners", "verreault")
        # Weeks of 03-16 (1 pt), 03-23 (0) and 03-30 (0): 1 / 3 pts per week.
        assert "0.3 pts/wk." in capsys.readouterr().out

    def test_unmatched_term_warns_with_the_owners_found(self, monkeypatch, capsys):
        self._board(monkeypatch, self.CARDS, "--owners", "verreault", "--xowners", "Nobody")
        err = capsys.readouterr().err
        assert "--xowners 'Nobody' matches no card owner" in err
        assert "--owners 'verreault'" not in err
        assert "laurie.harvey@fsaa.ulaval.ca, sebastien.verreault.1@ulaval.ca" in err

    def test_active_filters_are_shown_in_the_summary(self, monkeypatch, capsys):
        self._board(monkeypatch, self.CARDS, "--owners", "verreault", "--xowners", "harvey",
                    "--exclude-periods", "2026-01-05:2026-01-11")
        out = capsys.readouterr().out
        assert "verreault except harvey" in out
        assert "2026-01-05 → 2026-01-11" in out

    def test_malformed_txt_is_a_data_error_not_a_usage_error(self, tmp_path, monkeypatch, capsys):
        path = tmp_path / "throughput.txt"
        path.write_text("3,4,x,5", encoding="utf-8")
        monkeypatch.setattr("sys.argv", ["monte_carlo.py", "-f", str(path), "-p", "1", "-w", "2"])
        with pytest.raises(SystemExit) as exc:
            main()
        assert exc.value.code == 1
        err = capsys.readouterr().err
        assert "Could not read" in err and "usage:" not in err


class TestUnownedBoardTarget:
    CARDS = [
        {"owner": owner, "columnState": "Start",
         "customFields": [{"label": "Size", "value": size}]}
        for owner, size in [("alice@example.com", "Small"), ("bob@example.com", "Medium"),
                            (None, "Large")]
    ] + [{"owner": "alice@example.com", "doneAt": "2026-03-16T10:00:00Z",
          "customFields": [{"label": "Size", "value": "Small"}]}]

    def _target(self, monkeypatch, *flags):
        captured = {}
        monkeypatch.setattr("montecarlo.cli.fetch_cards", lambda *args, **kwargs: self.CARDS)
        monkeypatch.setattr("montecarlo.cli.make_charts",
                            lambda *args, **kwargs: captured.setdefault("target", args[2]))
        monkeypatch.setattr("sys.argv", [
            "monte_carlo.py", "--board", "b", "--api-key", "k", "--include-todo",
            "-w", "2", "-n", "50", *flags,
        ])
        main()
        return captured["target"]

    def test_unowned_cards_are_left_out_of_a_filtered_target(self, monkeypatch, capsys):
        assert self._target(monkeypatch, "--owners", "alice") == SCORES["Small"]
        assert "1 unowned board card(s) left out of the target" in capsys.readouterr().out

    def test_include_unowned_counts_them(self, monkeypatch, capsys):
        target = self._target(monkeypatch, "--owners", "alice", "--include-unowned")
        assert target == SCORES["Small"] + SCORES["Large"]
        assert "left out of the target" not in capsys.readouterr().out

    def test_without_an_owner_filter_every_card_counts(self, monkeypatch, capsys):
        assert self._target(monkeypatch) == SCORES["Small"] + SCORES["Medium"] + SCORES["Large"]
        assert "left out of the target" not in capsys.readouterr().out

    def test_priority_cards_are_left_out_and_reported(self, monkeypatch, capsys):
        priority = {"owner": "alice@example.com", "columnState": "Start",
                    "customFields": [{"label": "Size", "value": "Large"},
                                     {"label": "Prioritaire", "value": True}]}
        monkeypatch.setattr(self, "CARDS", self.CARDS + [priority])
        assert self._target(monkeypatch, "--owners", "alice") == SCORES["Small"]
        assert ("1 priority/exception board card(s) left out of the target"
                in capsys.readouterr().out)

    @pytest.mark.parametrize("flags,shown", [([], True), (["--hide-unplanned"], False)])
    def test_unplanned_bars_shown_unless_hidden(self, monkeypatch, flags, shown):
        captured = {}
        monkeypatch.setattr("montecarlo.cli.fetch_cards", lambda *args, **kwargs: self.CARDS)
        monkeypatch.setattr("montecarlo.cli.make_charts",
                            lambda *args, **kwargs: captured.update(kwargs))
        monkeypatch.setattr("sys.argv", [
            "monte_carlo.py", "--board", "b", "--api-key", "k", "-p", "1",
            "-w", "2", "-n", "50", *flags,
        ])
        main()
        assert captured["show_unplanned"] is shown

    def test_xowners_also_leaves_unowned_cards_out(self, monkeypatch):
        assert self._target(monkeypatch, "--xowners", "bob") == SCORES["Small"]


class TestWipProgress:
    CARDS = [
        {"columnState": state, "customFields": [{"label": "Size", "value": size}]}
        for state, size in [("Start", "Small"), ("In Progress", "Medium"), ("Buffer", "Large")]
    ] + [{"doneAt": "2026-03-16T10:00:00Z", "customFields": [{"label": "Size", "value": "Small"}]}]

    def _run(self, monkeypatch, *flags):
        captured = {}
        monkeypatch.setattr("montecarlo.cli.fetch_cards", lambda *args, **kwargs: self.CARDS)
        monkeypatch.setattr("montecarlo.cli.make_charts",
                            lambda *args, **kwargs: captured.update(target=args[2], **kwargs))
        monkeypatch.setattr("sys.argv", [
            "monte_carlo.py", "--board", "b", "--api-key", "k", "-w", "2", "-n", "50", *flags,
        ])
        main()
        return captured

    def test_only_the_remaining_share_of_wip_is_simulated(self, monkeypatch, capsys):
        captured = self._run(monkeypatch, "--include-todo", "--include-wip", "--wip-progress", "25")
        # Small 1 + (Medium 3 + Large 5) × 75 %.
        assert captured["target"] == 1 + 8 * 0.75
        assert captured["wip_progress"] == 25
        assert "7 pts  (0×X-Small + 1×Small + 1×Medium + 1×Large + 0×X-Large)  " \
               "−2 pts (WIP 25% done)" in capsys.readouterr().out

    def test_no_progress_keeps_the_whole_wip(self, monkeypatch):
        assert self._run(monkeypatch, "--include-wip")["target"] == 8

    @pytest.mark.parametrize("flags,message", [
        (["--include-todo", "--wip-progress", "50"], "requires --include-wip"),
        (["--include-wip", "--wip-progress", "100"], "between 0 and 100"),
        (["--include-wip", "--wip-progress", "-5"], "between 0 and 100"),
    ])
    def test_invalid_use_is_a_usage_error(self, monkeypatch, capsys, flags, message):
        with pytest.raises(SystemExit) as exc:
            self._run(monkeypatch, *flags)
        assert exc.value.code == 2
        assert message in capsys.readouterr().err


class TestHelp:
    def test_options_are_grouped_by_topic(self):
        help_text = build_parser().format_help()
        headings = ["\n" + heading for heading in (
            "data source:", "card filters:", "target: work left to deliver:",
            "duration", "history", "simulation:", "chart and output:", "other:",
        )]
        positions = [help_text.index(heading) for heading in headings]
        assert positions == sorted(positions)
        assert help_text.index("--wip-progress") > help_text.index("target: work left")
        assert help_text.startswith("usage: ") and "(-w WEEKS | -e DATE) TARGET" in help_text


class TestRemainingCliPaths:
    def test_owner_filter_on_txt_totals_is_a_usage_error(self, tmp_path, monkeypatch, capsys):
        path = tmp_path / "throughput.txt"
        path.write_text("3,4,5", encoding="utf-8")
        monkeypatch.setattr("sys.argv", [
            "monte_carlo.py", "-f", str(path), "-p", "1", "-w", "2", "--owners", "Alice",
        ])
        with pytest.raises(SystemExit) as exc:
            main()
        assert exc.value.code == 2
        err = capsys.readouterr().err
        assert "usage:" in err and "not TXT totals" in err

    def test_board_totals_are_shown_when_cards_have_no_size(self, monkeypatch, capsys):
        cards = [
            {"columnState": "Start", "customFields": []},
            {"columnState": "Start", "customFields": []},
            {"doneAt": "2026-03-16T10:00:00Z", "customFields": []},
        ]
        monkeypatch.setattr("montecarlo.cli.fetch_cards", lambda *args, **kwargs: cards)
        monkeypatch.setattr("montecarlo.cli.make_charts", lambda *args, **kwargs: None)
        monkeypatch.setattr("sys.argv", [
            "monte_carlo.py", "--board", "b", "--api-key", "k", "--include-todo",
            "--uniform-size", "2", "-w", "2", "-n", "50",
        ])
        main()
        # With --uniform-size there's no size mix to merge the cards into,
        # so their point total is the only place they show up.
        assert "4 pts  (0×X-Small + 0×Small + 0×Medium + 0×Large + 0×X-Large)  " \
               "(4 pts To Do (2 cards))" in capsys.readouterr().out


class TestMidWeekStart:
    def test_counts_only_the_days_left_and_names_the_weekday(self, tmp_path, monkeypatch, capsys):
        captured = {}
        monkeypatch.setattr("montecarlo.cli.make_charts",
                            lambda *args, **kwargs: captured.update(n_weeks=args[3], n_workdays=args[7]))
        monkeypatch.setattr("sys.argv", [
            "monte_carlo.py", "-f", SAMPLE_KANBAN_CSV, "-m", "3",
            "-d", "2026-12-02", "-e", "2026-12-18", "-v", "1", "-n", "50", "--lang", "fr",
        ])
        main()
        assert captured == {"n_weeks": 3, "n_workdays": 12}
        assert "2026-12-02 (mercredi)" in capsys.readouterr().out

    def test_duration_is_shown_in_calendar_weeks(self, tmp_path, monkeypatch, capsys):
        captured = {}
        monkeypatch.setattr("montecarlo.cli.make_charts",
                            lambda *args, **kwargs: captured.update(kwargs))
        monkeypatch.setattr("sys.argv", [
            "monte_carlo.py", "-f", SAMPLE_KANBAN_CSV, "-m", "3",
            "-d", "2026-12-02", "-e", "2026-12-18", "-n", "50", "--lang", "fr",
        ])
        main()
        out = capsys.readouterr().out
        # 13 workdays: 2.6 weeks, though 3 whole weeks are simulated.
        assert "2.6 semaines (jusqu'au 2026-12-18)" in out
        assert "Probabilité de livrer en ≤ 2.6 sem." in out
        assert captured["duration_weeks"] == 2.6

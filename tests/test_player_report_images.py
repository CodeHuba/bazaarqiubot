import copy
from datetime import datetime, timedelta
import importlib.util
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace

from PIL import Image, ImageColor
import pytest


@pytest.fixture
def reports(monkeypatch, tmp_path):
    source = Path(__file__).parents[1] / 'plugins/bazaar_plugin'
    package = ModuleType('report_image_tests')
    package.__path__ = [str(source)]
    monkeypatch.setitem(sys.modules, package.__name__, package)
    modules = []
    for name in ('player_report', 'chart', 'history_chart'):
        spec = importlib.util.spec_from_file_location(f'{package.__name__}.{name}', source / f'{name}.py')
        module = importlib.util.module_from_spec(spec)
        monkeypatch.setitem(sys.modules, spec.name, module)
        spec.loader.exec_module(module)
        modules.append(module)
    shared, stat, history = modules
    monkeypatch.setattr(stat, '_CHART_DIR', tmp_path)
    monkeypatch.setattr(history, '_CHART_DIR', tmp_path)
    return SimpleNamespace(shared=shared, stat=stat, history=history, directory=tmp_path)


def samples(count=4, position=150):
    start = datetime(2026, 10, 25, 23, 59)
    return [
        {'timestamp': (start+timedelta(minutes=i)).strftime('%Y-%m-%d %H:%M:%S'),
         'rating': 800+i*5, 'position': position}
        for i in range(count)
    ]


def test_downsample_keeps_isolated_peaks_and_best_rank(reports):
    points = samples(2500)
    points[317]['rating'] = 5000
    points[1901]['position'] = 1
    selected = reports.stat._downsample(points)
    assert len(selected) <= 300
    assert selected[0] == points[0] and selected[-1] == points[-1]
    assert points[317] in selected and points[1901] in selected


def test_history_uses_last_three_active_days_and_cross_day_baseline(reports):
    ratings = [800, 805, 805, 812, 812, 820, 820, 829, 829, 839]
    points = [
        {'timestamp': f'2026-10-{17+i:02d} 23:00:00', 'rating': rating, 'position': 150}
        for i, rating in enumerate(ratings)
    ][::-1]
    before = copy.deepcopy(points)
    days = reports.history.parse_history(points)
    assert [day['date'] for day in days] == [f'2026-10-{d}' for d in (22, 24, 26)]
    assert [day['day_delta'] for day in days] == [8, 9, 10]
    assert days[0]['games'][0]['prev_r'] == 812
    assert points == before


@pytest.mark.parametrize('count,position', [(1, 1), (4, 150), (4, 0), (4, None)])
def test_stat_renders_single_point_constant_rank_and_unranked(reports, count, position):
    path = reports.stat.generate_stat_chart('长用户名测试'*5, samples(count, position), 18)
    with Image.open(path) as image:
        assert image.width == 1080
        assert 1200 <= image.height <= 1600
        image.verify()


def test_dense_history_keeps_every_record_and_bounds_each_page(reports):
    points = samples(122)
    days = reports.history.parse_history(points)
    chunks = reports.history.paginate_history(days)
    flattened = [game for page in chunks for chunk in page for game in chunk['games']]
    assert flattened == days[0]['games']
    assert len(flattened) == 121
    paths = reports.history.generate_history_charts('../unsafe-name', points, season_id=19)
    assert len(paths) == len(chunks) > 1
    assert len(set(paths)) == len(paths)
    for path in paths:
        assert Path(path).parent == reports.directory
        with Image.open(path) as image:
            assert image.width == 1080 and image.height <= reports.history.MAX_PAGE_HEIGHT
            image.verify()


def test_history_colorblind_mode_and_win_labels(reports, monkeypatch):
    texts = []
    original = reports.shared.Report.text

    def capture(self, x, y, value, *args, **kwargs):
        texts.append(str(value))
        return original(self, x, y, value, *args, **kwargs)

    monkeypatch.setattr(reports.shared.Report, 'text', capture)
    normal = reports.history.generate_history_charts('Example', samples(2), season_id=19)
    alternate = reports.history.generate_history_charts('Example', samples(2), True, 19)
    assert normal != alternate
    assert '9胜' in texts and 'S19' in texts
    assert not any('约' in text for text in texts)
    x = reports.shared.PAD+5
    y = reports.history.BODY_START+reports.history.DAY_HEADING+73
    with Image.open(normal[0]) as image:
        assert image.getpixel((x, y)) == ImageColor.getrgb(reports.shared.GAIN_BG)
    with Image.open(alternate[0]) as image:
        assert image.getpixel((x, y)) == ImageColor.getrgb(reports.shared.CB_GAIN_BG)


def test_no_rating_changes_produce_no_history_pages(reports):
    points = samples(4)
    for point in points:
        point['rating'] = 800
    assert reports.history.generate_history_charts('Example', points, season_id=19) == []
    assert reports.stat.generate_stat_chart('Example', [], 19) == ''


def active_day_samples(counts):
    points = [{'timestamp': '2026-10-20 23:59:00', 'rating': 800, 'position': 150}]
    rating = 800
    for day, count in enumerate(counts, 21):
        for index in range(count):
            rating += 1 if index%2 else -1
            points.append({'timestamp': f'2026-10-{day} {index//60:02d}:{index%60:02d}:00',
                           'rating': rating, 'position': 150})
    return points


@pytest.mark.parametrize('counts,columns', [([4, 3, 4, 13, 9], 4), ([25]*3, 5)])
def test_common_histories_fit_one_image_without_shrinking_text(reports, monkeypatch, counts, columns):
    points = active_day_samples(counts)
    history = reports.history.parse_history(points)
    assert reports.history.choose_columns(history) == columns
    chunks = reports.history.paginate_history(history, columns=columns)
    assert len(chunks) == 1
    assert sum(len(chunk['games']) for chunk in chunks[0]) == sum(counts[-3:])
    wins = []
    original = reports.shared.Report.text

    def capture(self, x, y, value, *args, **kwargs):
        if str(value).endswith('胜'):
            wins.append((str(value), args[0]))
        return original(self, x, y, value, *args, **kwargs)

    monkeypatch.setattr(reports.shared.Report, 'text', capture)
    paths = reports.history.generate_history_charts('Example', points, season_id=19)
    assert len(paths) == 1
    assert len(wins) == sum(counts[-3:])
    assert all(size == 29 for _, size in wins)
    with Image.open(paths[0]) as image:
        assert image.width == 1080 and image.height <= reports.history.MAX_PAGE_HEIGHT


def test_very_dense_multiday_history_still_paginates_without_losing_records(reports):
    points = active_day_samples([40]*5)
    history = reports.history.parse_history(points)
    columns = reports.history.choose_columns(history)
    pages = reports.history.paginate_history(history, columns=columns)
    assert len(pages) > 1
    expected = [game for day in reversed(history) for game in day['games']]
    actual = [game for page in pages for chunk in page for game in chunk['games']]
    assert actual == expected

from linebeads.entry import app
from linebeads.pipeline import execute, open_fixture, preview

ROUTE = '/api/linebeads'


def test_rectification_stage_is_present_and_conserves_slots():
    report = preview()
    stage = report['sections'][7]
    assert stage['key'] == 'replay_rectification'
    summary = {row['核对项']: row for row in stage['records'] if '核对项' in row}
    # 样例保住 3 张当夜已分派的实绩超线单（LB-1235/1248/1251）
    assert summary['保住的实绩超线单']['数量'] == 3
    used_ot = summary['已用追加工位']['工位']
    cap_ot = summary['班长追加工位']['工位']
    balance = summary['追加工位结余']['工位']
    assert used_ot + balance == cap_ot
    # 真漏查 LB-1243 在追加额度内补回
    evidence = [row for row in stage['records'] if row.get('单号') == 'LB-1243']
    assert evidence and evidence[0]['整改处置'] == '整改已排'


def test_overtime_zero_leaves_missed_ticket_pending():
    report = preview(overtime=0)
    stage = report['sections'][7]
    row = next(row for row in stage['records'] if row.get('单号') == 'LB-1243')
    assert row['整改处置'] == '整改候补' and row['占用追加工位'] == 0


def test_more_overtime_does_not_change_frozen_features():
    tight = preview(overtime=0)
    wide = preview(overtime=6)
    assert tight['feature_stamp'] == wide['feature_stamp']
    assert tight['rows'] == wide['rows']


def test_rectification_is_order_independent_on_full_batch():
    dataset = open_fixture()
    forward = execute(dataset['records'], overtime=4)
    backward = execute(list(reversed(dataset['records'])), overtime=4)
    assert forward['run_id'] == backward['run_id']
    assert forward['sections'][7]['records'] == backward['sections'][7]['records']


def test_repeated_rectification_run_is_identical():
    assert preview(overtime=2) == preview(overtime=2)


def test_api_accepts_and_applies_overtime():
    client = app.test_client()
    no_overtime = client.post(ROUTE + '/run', json={'overtime': 0}).get_json()
    with_overtime = client.post(ROUTE + '/run', json={'overtime': 5}).get_json()
    assert no_overtime['overtime'] == 0 and with_overtime['overtime'] == 5
    assert with_overtime['sections'][7]['key'] == 'replay_rectification'


def test_api_rejects_invalid_overtime():
    client = app.test_client()
    for bad in (-1, 61, '3', True, 1.5):
        response = client.post(ROUTE + '/run', json={'overtime': bad})
        assert response.status_code == 422


def test_replay_trial_and_rectification_share_replay_window():
    # 整改凭证逐单对得上回放试算派工：漏查单的当夜处置来自试算 Job 而非评估态
    report = preview()
    stage = report['sections'][7]
    for row in stage['records']:
        if '单号' in row:
            assert row['当夜处置'] in {'已分派', '候补', '观察', '暂停', '人工判读'}
            assert row['占用纠偏工位'] + row['占用追加工位'] in (0, row['工位用量'])


def test_replay_uses_same_feature_stamp_as_live():
    # 训练与在线预测用一致的反光特征：回放、当班共享同一冻结特征版本
    report = preview()
    feature_stage = report['sections'][2]
    assert report['feature_stamp'] in feature_stage['summary']

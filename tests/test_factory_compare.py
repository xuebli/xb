"""运行模板实际生成的判定逻辑，防止误放行。"""
import runpy

import pytest

from xb.utils.template_engine import TemplateEngine


@pytest.fixture(scope='module')
def compare(tmp_path_factory):
    root = tmp_path_factory.mktemp('compare')
    TemplateEngine().render_project(target_dir=root, package_name='demo', enable_csv_test=True)
    module = runpy.run_path(str(root / 'backend/services/factory_test/result_compare.py'))
    return module['ResultComparator']().compare


@pytest.mark.parametrize('standard,reply,passed', [
    ('>=3.3 V', '200 mV', False), ('<=5V', '5000 mV', True), ('3.3~5 V', '3300mV', True),
    ('<5 V', '5000mV', False), ('>=3.3', '2.8 V (12 ms)', False),
    ('>=3.3 V', '2.8 V (12 ms)', False), ('>=3.3V', '3.4V (1 ms)', True),
    ('>=3.3', '电压2.8 V (12 ms)', False), ('>=3.3 V', '电压-5 V', False),
    ('-6~-4 V', '电压−5 V', True), ('>=3.3 V', '电压3300mV（耗时12 ms）', True),
    ('>=3.3 V', '10 A', False), ('>=3.3 V', '200', False), ('>=3.3 V', '2 V; 5 V', False),
    ('5000~5200', '5V=5167mV', True), ('>5V', '5V=5167mV', True),
    ('<0.5 mA', '420 µA', True), ('-10~0 ℃', '-2 °C', True), ('>=3.3', '1 2 3 4', False),
    ('>=3.3 xyz', '5 xyz', False), ('>=3.3 V', 'no reply', False), ('OK|CRC', 'CRC OK', True),
    ('OK', 'NOK', False), ('OK|CRC', 'NOK CRC', False), ('OK', 'STATUS:OK;', True),
    ('OK', 'NOT OK', False), ('OK', 'OKAY', False), ('echo', 'echo:SN001', True),
    ('>=3.3', '读取失败，耗时 12 ms', False), ('>=3.3', '12ms', False),
    ('>=3.3', '耗时：12 毫秒', False), ('<=20 ms', '耗时 12 ms', True),
    ('>=3.3', '4.2 V (12 ms)', True), ('>=3.3 V', '读取失败，耗时 12 ms', False),
    ('<=500 mV', '1,200 mV', False), ('>=1 V', '1,200 mV', True),
    ('1.2~1.3 V', '1,200.50 mV', True), ('<=500 mV', '12,34 mV', False),
    ('<0 V', '-1,200 mV', True), ('>1 MV', '1,200,000 V', True),
])
def test_measurements(compare, standard, reply, passed):
    assert compare(standard=standard, response=reply).passed is passed


@pytest.mark.parametrize('standard,sn,reply,passed', [
    ('{sn}', '', '', False), ('SN:{sn}', ' ', 'SN:X01', False), ('SN:{sn}', 'X01', 'SN:X010', False),
    ('{sn}', 'X01', 'AX01', False), ('{sn}', 'X01', 'X01-A', False),
    ('SN:{sn}|OK', 'A.0+1', 'OK SN:A.0+1;', True), ('{sn}', 'A|B', 'A B', False),
    ('SN:{sn}', 'X01', 'OLD_SN:X01;SN:X02', False), ('SN:{sn}', 'X01', 'OLD_SN:X01', False),
    ('SN:{sn}', 'X01', 'OLD_SN:X02;SN:X01', True), ('SN:{sn}', 'X01', 'SN:X01;SN:X02', False),
    ('{sn}', 'X01', 'OLD_SN:X01;SN:X02', False), ('SN:{sn}', 'AB/01:23', 'SN: AB/01:23;', True),
    ('{sn}', 'X01', 'OLD_SN:X01', False), ('{sn}', 'X01', 'X01', True),
    ('SN:{sn}', 'X01', 'SN:X01+2', False), ('SN:{sn}', 'X01', 'SN:X01:2', False),
])
def test_complete_sn(compare, standard, sn, reply, passed):
    assert compare(standard=standard, sn=sn, response=reply).passed is passed

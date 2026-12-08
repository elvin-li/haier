from abc import abstractmethod, ABC
from types import MappingProxyType
from typing import List

from homeassistant.components.sensor import SensorDeviceClass, SensorStateClass
from homeassistant.components.switch import SwitchDeviceClass
from homeassistant.const import Platform, UnitOfTemperature, PERCENTAGE, UnitOfVolume, UnitOfEnergy, UnitOfTime

_EMPTY_MAP = MappingProxyType({})
_NUMBER_DATA_TYPES = frozenset(('integer', 'double'))
_BOOL_STRINGS = frozenset(('true', 'false'))
_CLIMATE_FEATURE_FIELDS = (
    ('targetTemperature', 'operationMode', 'windSpeed'),
    # 分区双风口空调
    ('targetTemperature', 'operationMode', 'windSpeedL', 'windSpeedR'),
)
_CONTROL_ATTRS = frozenset(('washprog', 'partitionwashstatus', 'runningmode', 'drycycle'))
_TEMP_SETTER_CANDIDATES = ('scourTargetTemp', 'targetTemperature', 'targetTemp')


class HaierAttribute:

    __slots__ = ('_key', '_display_name', '_platform', '_options', '_ext')

    def __init__(self, key: str, display_name: str, platform: Platform, options: dict | None = None, ext: dict | None = None):
        self._key = key
        self._display_name = display_name
        self._platform = platform
        self._options = _EMPTY_MAP if options is None else options
        self._ext = _EMPTY_MAP if ext is None else ext

    @property
    def key(self) -> str:
        return self._key

    @property
    def display_name(self) -> str:
        return self._display_name

    @property
    def platform(self) -> Platform:
        return self._platform

    @property
    def options(self) -> dict:
        return self._options

    @property
    def ext(self) -> dict:
        return self._ext


class HaierAttributeParser(ABC):

    @abstractmethod
    def parse_attribute(self, attribute: dict) -> HaierAttribute:
        pass

    @abstractmethod
    def parse_global(self, attributes: List[dict]):
        pass


class V1SpecAttributeParser(HaierAttributeParser, ABC):

    @staticmethod
    def _build_select_data(data_list: List[dict]) -> tuple[dict, list]:
        value_comparison_table = {}
        options = []
        for item in data_list:
            desc = item['desc']
            data = item['data']
            value_comparison_table[str(data)] = desc
            value_comparison_table[str(desc)] = data
            options.append(desc)
        return value_comparison_table, options

    @staticmethod
    def _temp_options_from_step(data_step: dict) -> dict:
        return {
            'min_temp': float(data_step['minValue']),
            'max_temp': float(data_step['maxValue']),
            'target_temperature_step': float(data_step.get('step', 1)),
        }

    @staticmethod
    def _find_attr_by_name(attributes: List[dict], name: str) -> dict:
        for attr in attributes:
            if attr['name'] == name:
                return attr
        raise RuntimeError(f'{name} attr not found')

    def parse_attribute(self, attribute: dict) -> HaierAttribute:
        # 缺少 value 的属性无法驱动实体状态
        if 'value' not in attribute:
            return None

        if not attribute['writable']:
            return self._parse_as_sensor(attribute) if attribute['readable'] else None

        value_range = attribute['valueRange']
        vr_type = str(value_range.get('type', '')).lower()
        if vr_type == 'step':
            data_type = value_range['dataStep'].get('dataType')
            if isinstance(data_type, str) and data_type.lower() in _NUMBER_DATA_TYPES:
                return self._parse_as_number(attribute)

        if vr_type == 'list':
            # 单项布尔命令（如强制杀菌动作）使用 button，避免出现无效的 select 选项
            data_list = value_range.get('dataList', ())
            if len(data_list) == 1 and str(data_list[0].get('data')).lower() in _BOOL_STRINGS:
                return self._parse_as_button(attribute)

            # 在 select 判定前识别二元开关
            if len(data_list) == 2 and V1SpecAttributeParser._is_binary_list(data_list):
                return self._parse_as_switch(attribute)

            return self._parse_as_select(attribute)

        return None

    def parse_global(self, attributes: List[dict]):
        all_attribute_keys = {attribute['name'] for attribute in attributes}

        is_climate = False
        for feature_fields in _CLIMATE_FEATURE_FIELDS:
            if all(field in all_attribute_keys for field in feature_fields):
                yield self._parse_as_climate(attributes, feature_fields)
                is_climate = True
                break

        # 燃气热水器
        if 'outWaterTemp' in all_attribute_keys and 'targetTemp' in all_attribute_keys and 'totalUseGasL' in all_attribute_keys:
            yield self._parse_as_gas_water_heater(attributes)
        # 储水式电热水器：targetTemperature 为只读，控温走可写的 scourTargetTemp；排除同样含 targetTemperature 的空调
        elif (
            not is_climate
            and 'targetTemperature' in all_attribute_keys
            and 'currentTemperature' in all_attribute_keys
            and 'heatingMode' in all_attribute_keys
            and (setter := self._find_temperature_setter(attributes)) is not None
        ):
            yield self._parse_as_electric_water_heater(attributes, setter=setter)

        # 窗帘
        if 'openDegree' in all_attribute_keys:
            yield self._parse_as_cover(attributes)

        # 对 LIST 类型的指定模式属性额外生成 Select 实体用于切换模式
        for attr in attributes:
            if (
                attr['name'].lower() in _CONTROL_ATTRS
                and str(attr['valueRange'].get('type', '')).lower() == 'list'
            ):
                value_comparison_table, options = V1SpecAttributeParser._build_select_data(
                    attr['valueRange']['dataList']
                )
                yield HaierAttribute(
                    attr['name'] + '_sel',
                    attr['desc'],
                    Platform.SELECT,
                    {'options': options},
                    {'value_comparison_table': value_comparison_table, 'data_key': attr['name']},
                )

    @staticmethod
    def _is_binary_list(data_list) -> bool:
        d0 = data_list[0].get('data')
        d1 = data_list[1].get('data')
        return (
            isinstance(d0, str) and d0.lower() in _BOOL_STRINGS
            and isinstance(d1, str) and d1.lower() in _BOOL_STRINGS
        )

    @staticmethod
    def _parse_as_sensor(attribute):
        value_range = attribute['valueRange']
        vr_type = str(value_range.get('type', '')).lower()
        data_list = value_range.get('dataList', ())
        if vr_type == 'list' and len(data_list) == 2 and V1SpecAttributeParser._is_binary_list(data_list):
            return HaierAttribute(attribute['name'], attribute['desc'], Platform.BINARY_SENSOR)

        options = {}
        ext = {}
        if vr_type == 'list':
            value_comparison_table = {
                str(item['data']): item['desc'] for item in data_list
            }
            options['device_class'] = SensorDeviceClass.ENUM
            options['options'] = list(value_comparison_table.values())
            ext['value_comparison_table'] = value_comparison_table
        elif vr_type == 'step':
            state_class, device_class, unit = V1SpecAttributeParser._guess_state_class_device_class_and_unit(attribute)
            if device_class:
                options['device_class'] = device_class
            if state_class:
                options['state_class'] = state_class
            if unit:
                options['native_unit_of_measurement'] = unit

        return HaierAttribute(attribute['name'], attribute['desc'], Platform.SENSOR, options, ext)

    @staticmethod
    def _parse_as_number(attribute):
        step = attribute['valueRange']['dataStep']
        options = {
            'native_min_value': float(step['minValue']),
            'native_max_value': float(step['maxValue']),
            'native_step': step['step']
        }

        _, _, unit = V1SpecAttributeParser._guess_state_class_device_class_and_unit(attribute)
        if unit:
            options['native_unit_of_measurement'] = unit

        return HaierAttribute(attribute['name'], attribute['desc'], Platform.NUMBER, options)

    @staticmethod
    def _parse_as_select(attribute):
        value_comparison_table, options = V1SpecAttributeParser._build_select_data(
            attribute['valueRange']['dataList']
        )
        return HaierAttribute(
            attribute['name'],
            attribute['desc'],
            Platform.SELECT,
            {'options': options},
            {'value_comparison_table': value_comparison_table},
        )

    @staticmethod
    def _parse_as_switch(attribute):
        return HaierAttribute(attribute['name'], attribute['desc'], Platform.SWITCH, {'device_class': SwitchDeviceClass.SWITCH})

    @staticmethod
    def _parse_as_button(attribute):
        item = attribute['valueRange']['dataList'][0]
        return HaierAttribute(
            attribute['name'],
            attribute['desc'],
            Platform.BUTTON,
            ext={'command_value': item['data']}
        )

    @staticmethod
    def _parse_as_climate(attributes: List[dict], feature_fields):
        target_temperature_attr = V1SpecAttributeParser._find_attr_by_name(attributes, 'targetTemperature')
        options = V1SpecAttributeParser._temp_options_from_step(target_temperature_attr['valueRange']['dataStep'])
        ext = {
            'customize': True,
            'exist_multiple_vents': 'windSpeedL' in feature_fields
        }
        return HaierAttribute('climate', 'Climate', Platform.CLIMATE, options, ext)

    @staticmethod
    def _parse_as_gas_water_heater(attributes: List[dict]):
        target_temperature_attr = V1SpecAttributeParser._find_attr_by_name(attributes, 'targetTemp')
        options = V1SpecAttributeParser._temp_options_from_step(target_temperature_attr['valueRange']['dataStep'])
        return HaierAttribute('gas_water_heater', 'GasWaterHeater', Platform.WATER_HEATER, options, {'customize': True})

    @staticmethod
    def _find_temperature_setter(attributes: List[dict]):
        """查找真正可写的温度控制属性（电热水器优先选择 scourTargetTemp）。"""
        matched = {}
        for attr in attributes:
            name = attr['name']
            if (
                name in _TEMP_SETTER_CANDIDATES
                and name not in matched
                and attr.get('writable')
                and str(attr['valueRange'].get('type', '')).lower() == 'step'
            ):
                matched[name] = attr
                if name == _TEMP_SETTER_CANDIDATES[0]:
                    return attr
        for name in _TEMP_SETTER_CANDIDATES:
            if name in matched:
                return matched[name]
        return None

    @staticmethod
    def _parse_as_electric_water_heater(attributes: List[dict], setter: dict | None = None):
        if setter is None:
            setter = V1SpecAttributeParser._find_temperature_setter(attributes)
        if setter is None:
            raise RuntimeError('writable temperature attribute not found')

        options = V1SpecAttributeParser._temp_options_from_step(setter['valueRange']['dataStep'])

        heating_mode_value_by_option = {}
        for attr in attributes:
            if attr['name'] == 'heatingMode':
                for item in attr['valueRange']['dataList']:
                    # 0 为“未设置”，不作为可选的加热模式
                    if str(item['data']) != '0':
                        heating_mode_value_by_option[item['desc']] = str(item['data'])
                break

        heating_mode_option_by_value = {
            value: option for option, value in heating_mode_value_by_option.items()
        }
        default_operation = '整胆加热' if '整胆加热' in heating_mode_value_by_option \
            else next(iter(heating_mode_value_by_option), None)

        ext = {
            'customize': True,
            'water_heater_type': 'electric',
            'set_temperature_key': setter['name'],
            'target_temperature_key': 'targetTemperature',
            'current_temperature_key': 'currentTemperature',
            'on_off_key': 'onOffStatus',
            'heating_mode_key': 'heatingMode',
            'heating_mode_value_by_option': heating_mode_value_by_option,
            'heating_mode_option_by_value': heating_mode_option_by_value,
            'default_operation': default_operation
        }

        return HaierAttribute('water_heater', 'ElectricWaterHeater', Platform.WATER_HEATER, options, ext)

    @staticmethod
    def _parse_as_cover(attributes: List[dict]):
        open_degree_attr = V1SpecAttributeParser._find_attr_by_name(attributes, 'openDegree')
        step = open_degree_attr['valueRange']['dataStep']
        options = {
            'native_min_value': float(step['minValue']),
            'native_max_value': float(step['maxValue']),
            'native_step': step['step']
        }
        return HaierAttribute('cover', 'Cover', Platform.COVER, options, {'customize': True})

    @staticmethod
    def _guess_state_class_device_class_and_unit(attribute) -> tuple[str | None, str | None, str | None]:
        """根据属性描述推断 state_class、device_class 与单位。"""
        desc = attribute['desc']
        state_class = None

        if '累计' in desc:
            state_class = SensorStateClass.TOTAL

        if '本次' in desc:
            state_class = SensorStateClass.TOTAL_INCREASING

        if '温度' in desc:
            return state_class, SensorDeviceClass.TEMPERATURE, UnitOfTemperature.CELSIUS

        if '湿度' in desc:
            return state_class, SensorDeviceClass.HUMIDITY, PERCENTAGE

        if '用水量' in desc:
            return state_class, SensorDeviceClass.WATER, UnitOfVolume.LITERS

        if '用气量' in desc:
            return state_class, SensorDeviceClass.GAS, UnitOfVolume.LITERS

        if '用电量' in desc:
            return state_class, SensorDeviceClass.ENERGY, UnitOfEnergy.KILO_WATT_HOUR

        if '时间' in desc or '时长' in desc:
            return state_class, SensorDeviceClass.DURATION, UnitOfTime.MINUTES

        return state_class, None, None

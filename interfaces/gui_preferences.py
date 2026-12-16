"""Validated presentation preferences, independent of model and voice state."""
from copy import deepcopy
from dataclasses import asdict, dataclass
import json

PREFERENCE_KEY = 'gui_settings_v1'
TEXT_SIZES = {'Small': 16, 'Normal': 19, 'Large': 22}
REVEAL_INTERVALS = {'Slow': 45, 'Normal': 22, 'Fast': 10, 'Off': 0}


@dataclass(frozen=True)
class GuiPreferences:
    text_size: str = 'Normal'
    reply_speed: str = 'Normal'
    launch_in_tray: bool = False

    def validate(self):
        if self.text_size not in TEXT_SIZES or self.reply_speed not in REVEAL_INTERVALS:
            raise ValueError('Unknown text size or reply animation speed')
        if type(self.launch_in_tray) is not bool:
            raise ValueError('Launch in tray must be enabled or disabled')
        return self


def load_preferences(store):
    raw = store.preference(PREFERENCE_KEY)
    if raw is None:
        return GuiPreferences()
    try:
        fields = json.loads(raw)
        if not isinstance(fields, dict) or set(fields) != set(asdict(GuiPreferences())):
            raise ValueError('Unexpected settings fields')
        return GuiPreferences(**fields).validate()
    except (TypeError, ValueError) as exc:
        raise ValueError('Saved GUI settings are invalid; defaults are being used. Save Settings to replace them.') from exc


def save_preferences(store, preferences):
    preferences.validate()
    store.set_preference(PREFERENCE_KEY, json.dumps(asdict(preferences)))


def themed_preferences(theme, preferences):
    result = deepcopy(theme)
    result['sizes']['body'] = TEXT_SIZES[preferences.text_size]
    result['sizes']['text_scale'] = TEXT_SIZES[preferences.text_size] / 19
    result['sizes']['reply_interval'] = REVEAL_INTERVALS[preferences.reply_speed]
    return result


def hidden_launch(explicit_hidden, preferences, activation_requested=False):
    return (explicit_hidden or preferences.launch_in_tray) and not activation_requested

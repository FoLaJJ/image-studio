"""Model defaults and the server-side contract for user-selectable image options."""
import json
import re

RATIOS = ['1:1', '4:3', '3:2', '16:9', '3:4', '2:3', '9:16', '4:5', '5:4', '21:9']
QUALITY = {'low':'低', 'medium':'中', 'high':'高', 'xhigh':'超高', 'max':'最高'}
FORMATS = ['png','jpeg','webp']
BACKGROUNDS = {'opaque':'不透明', 'transparent':'透明'}
CONFIG_KEYS = {'ratios','resolutions','custom_size','qualities','formats','backgrounds','max_images'}

PIXELS = {
    '1K': {'1:1':'1024x1024','4:3':'1152x864','3:2':'1536x1024','16:9':'1280x720','3:4':'864x1152',
           '2:3':'1024x1536','9:16':'720x1280','4:5':'896x1120','5:4':'1120x896','21:9':'1568x672'},
    '2K': {'1:1':'2048x2048','4:3':'2048x1536','3:2':'2496x1664','16:9':'2560x1440','3:4':'1536x2048',
           '2:3':'1664x2496','9:16':'1440x2560','4:5':'1792x2240','5:4':'2240x1792','21:9':'2688x1152'},
    '4K': {'16:9':'3840x2160','9:16':'2160x3840'},
}


def defaults(channel):
    family = channel['protocol']
    model = (json.loads(channel['params']).get('model', channel['model']) if family == 'responses' else channel['model'])
    model = str(model).lower().removeprefix('models/')
    known_gpt = family in {'images','responses'} and ('gpt-image-' in model or family == 'responses')
    flexible = bool(re.search(r'gpt-image-2(?:\.(?:5|6))?(?:[-/]|$)', model))
    tiers = (['1K','2K','4K'] if flexible else ['1K']) if known_gpt else []
    ratios = (RATIOS if flexible else ['1:1','3:2','2:3']) if known_gpt else []
    custom_size = flexible and known_gpt
    if family == 'gemini':
        if 'nano-banana' in model or ('gemini-' in model and 'image' in model):
            ratios = RATIOS
            tiers = ['1K'] if model.startswith('gemini-2.5-') else ['1K','2K','4K']
            if any(mark in model for mark in ('nano-banana-2.1','nano-banana-3','3.1-flash-image')):
                ratios = RATIOS + ['1:4','4:1','1:8','8:1']
    if family == 'images' and model.startswith('dall-e-2'):
        ratios, tiers = ['1:1'], ['1K']
    return {
        'ratios':ratios, 'resolutions':tiers, 'custom_size':custom_size,
        'qualities':list(QUALITY)[:5 if 'gpt-image-2.5' in model or 'gpt-image-2.6' in model else 3] if known_gpt else [],
        'formats':FORMATS if known_gpt else [],
        'backgrounds':list(BACKGROUNDS) if known_gpt else [],
        'max_images':2,
    }


def validate_capabilities(value):
    if not isinstance(value,dict) or set(value) - CONFIG_KEYS:
        raise ValueError('能力配置包含未知字段')
    allowed = {'ratios':set(RATIOS + ['1:4','4:1','1:8','8:1']), 'resolutions':{'1K','2K','4K'},
               'qualities':set(QUALITY), 'formats':set(FORMATS), 'backgrounds':set(BACKGROUNDS)}
    for key, items in allowed.items():
        if key in value and (not isinstance(value[key],list) or any(not isinstance(item,str) or item not in items for item in value[key])):
            raise ValueError('能力配置中的比例、分辨率或枚举值无效')
    if 'custom_size' in value and type(value['custom_size']) is not bool:
        raise ValueError('自定尺寸必须用 true 或 false')
    if 'max_images' in value and (type(value['max_images']) is not int or not 1 <= value['max_images'] <= 2):
        raise ValueError('最大张数只能为 1 或 2')
    return value


def capabilities(channel):
    config = defaults(channel)
    dimension = channel['dimensions']
    native = channel['protocol'] == 'gemini'
    if dimension:
        config |= {
            'classic': {'ratios':['1:1','3:2','2:3'], 'resolutions':['1K'], 'custom_size':False},
            'extended': {'ratios':RATIOS, 'resolutions':['1K','2K','4K'], 'custom_size':True},
            'gemini': {'ratios':RATIOS, 'resolutions':['1K','2K','4K'], 'custom_size':False},
        }[dimension]
    config |= json.loads(channel['capabilities'])
    config['sizes'] = {}
    for level in config['resolutions']:
        group = {}
        for ratio in config['ratios']:
            if native or dimension == 'gemini':
                group[ratio] = f'{level}@{ratio}'
            elif (size := PIXELS[level].get(ratio)):
                group[ratio] = size
        if group:
            config['sizes'][level] = group
    if native:
        config['custom_size'] = False
    config['pricing'] = {
        'mode': channel['billing'], 'currency': channel['currency'],
        'image_rate': channel['image_rate'],
        'resolution_rates': json.loads(channel['resolution_rates'] or '{}'),
        'default_tier': ('1K' if dimension in {'classic', 'extended', 'gemini'} else
                         (config['resolutions'][0] if len(config['resolutions']) == 1 else '')),
        'tiered_rates': json.loads(channel['resolution_rates'] or '{}'),
    }
    return config


def edit_capable(channel):
    """Reference-image support is model-specific and follows the configured edit path."""
    from .providers import edit_support
    return edit_support(channel)[0]


def validate_options(channel, size, options, count):
    config = capabilities(channel)
    if count > config['max_images']:
        raise ValueError('此模型不支持所选张数')
    choices = {value for group in config['sizes'].values() for value in group.values()}
    if size != 'auto' and size not in choices:
        override = json.loads(channel['capabilities'])
        legacy_ratio = (not channel['dimensions'] and 'ratios' not in override and channel['protocol'] == 'gemini'
                        and size in {'1:1','3:2','2:3','16:9','9:16'})
        custom = re.fullmatch(r'(\d{1,4})x(\d{1,4})',size) if config['custom_size'] else None
        if custom:
            w, h = map(int, custom.groups())
            if (not w or not h or w % 16 or h % 16 or max(w,h) > 3840 or max(w,h) > min(w,h)*3
                    or not 655360 <= w*h <= 8294400):
                raise ValueError('自定义宽高须为 16 的倍数，长边不超过 3840，宽高比在 1:3 到 3:1 之间，总像素为 655360–8294400')
            if 'ratios' in override and len(config['ratios']) == 1:
                left,right = map(int,config['ratios'][0].split(':'))
                if w * right != h * left:
                    raise ValueError('此模型仅支持管理员指定的比例')
        elif not legacy_ratio:
            raise ValueError('尺寸与所选模型不匹配')
    for field, key in [('quality','qualities'),('output_format','formats'),('background','backgrounds')]:
        if options.get(field) and options[field] not in config[key]:
            raise ValueError('所选输出参数不适用于此模型')
    fixed = json.loads(channel['params'])
    requested = options.get('output_format') or fixed.get('output_format','png')
    background = options.get('background') or fixed.get('background')
    if background == 'transparent' and requested == 'jpeg':
        raise ValueError('透明背景请选 PNG 或 WebP')

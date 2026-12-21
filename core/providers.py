"""Adapters for image-only endpoints and configurable third-party JSON APIs."""
import base64
import binascii
import http.client
import io
import ipaddress
import json
import re
import secrets
import socket
import ssl
import time
from urllib.parse import quote, urlencode, urlsplit

from PIL import Image, ImageOps, UnidentifiedImageError

PROTOCOLS = {'images': 'OpenAI Images', 'responses': 'OpenAI Responses 生图工具',
             'gemini': 'Gemini 原生 generateContent', 'custom': '自定义 JSON 生图'}
AUTH = {'bearer': 'Authorization: Bearer', 'x-api-key': 'x-api-key', 'x-goog-api-key': 'x-goog-api-key'}
DEFAULT_ENDPOINTS = {
    'images': {'generate':'/v1/images/generations','edit':'/v1/images/edits','models':'/v1/models'},
    'responses': {'generate':'/v1/responses','edit':'/v1/responses','models':'/v1/models'},
    'gemini': {'generate':'/v1beta/models/{model}:generateContent','edit':'/v1beta/models/{model}:generateContent','models':'/v1beta/models'},
    'custom': {'generate':'', 'edit':'', 'models':'/v1/models'},
}
MIME = {'PNG': 'image/png', 'JPEG': 'image/jpeg', 'WEBP': 'image/webp'}
MAX_DOWNLOAD = 32 * 1024 * 1024
MAX_UPLOAD = 8 * 1024 * 1024
ALLOWED_SIZES = {'auto', '1024x1024', '1024x1536', '1536x1024', '1:1', '3:2', '2:3', '16:9', '9:16'}
SIZE_PRESETS = {
    'classic': {'1K': {'1:1':'1024x1024', '3:2':'1536x1024', '2:3':'1024x1536'}},
    'extended': {'1K': {'1:1':'1024x1024','3:2':'1536x1024','2:3':'1024x1536','16:9':'1344x768','9:16':'768x1344'},
                 '2K': {'1:1':'2048x2048','3:2':'2496x1664','2:3':'1664x2496','16:9':'2560x1440','9:16':'1440x2560'},
                 '4K': {'16:9':'3840x2160','9:16':'2160x3840'}},
    'gemini': {level: {ratio: f'{level}@{ratio}' for ratio in ('1:1','3:2','2:3','16:9','9:16')}
               for level in ('1K','2K','4K')},
}


def dimensions(channel):
    preferred = channel['dimensions']
    if preferred:
        return SIZE_PRESETS.get(preferred, {})
    if channel['protocol'] == 'gemini':
        presets = SIZE_PRESETS['gemini']
        return {'1K': presets['1K']} if channel['model'].lower().startswith('gemini-2.5-') else presets
    if channel['protocol'] == 'custom':
        return {}
    return SIZE_PRESETS['extended' if channel['protocol'] == 'images' and 'gpt-image-2' in channel['model'].lower() else 'classic']


UPSTREAM_SAFETY_ERROR = '生成内容未通过上游安全审核（HTTP 451），请调整提示词或参考素材后重试。'


class ProviderError(Exception):
    pass


def endpoint_path(value):
    bare = value.replace('{model}', 'model')
    if (not re.fullmatch(r'/[A-Za-z0-9._:/-]{1,250}', bare) or '//' in bare
            or any(part in {'.','..'} for part in bare.split('/'))):
        raise ValueError('端点须为同一 API 基础地址下的路径，可使用 {model}')
    return value


def endpoint(base, path, model=''):
    path = endpoint_path(path)
    base = base.rstrip('/')
    version = re.match(r'^/(v\d+(?:beta\d*|alpha\d*)?)(?=/)', path)
    if version:
        # A versioned override also works with a base that already includes its version.
        base = re.sub(r'/v\d+(?:beta\d*|alpha\d*)?$', '', base)
    return base + path.replace('{model}', quote(model.removeprefix('models/'),safe='-_.'))


def channel_endpoint(channel, operation):
    options = dict(channel)
    overrides = json.loads(options.get('endpoints','{}'))
    path = overrides.get(operation) or DEFAULT_ENDPOINTS[channel['protocol']][operation]
    return endpoint(channel['base_url'], path, channel.get('model','') if isinstance(channel,dict) else channel['model'])


def https_url(value):
    parsed = urlsplit(value)
    try:
        if (parsed.scheme != 'https' or not parsed.hostname or parsed.username or parsed.password
                or parsed.fragment or parsed.port == 0 or '\\' in value
                or any(ch.isspace() or ord(ch) < 33 for ch in value)):
            raise ValueError()
        parsed.hostname.encode('idna')
    except (ValueError, UnicodeError) as exc:
        raise ValueError('请输入有效的 HTTPS 地址') from exc
    return parsed


class PublicHTTPS(http.client.HTTPSConnection):
    """Connect to the validated address while retaining the original TLS hostname."""
    def connect(self):
        infos = socket.getaddrinfo(self.host, self.port, type=socket.SOCK_STREAM)
        if not infos or any(not ipaddress.ip_address(info[4][0].split('%')[0]).is_global for info in infos):
            raise OSError('Address is not public')
        for family, kind, proto, _, address in infos:
            raw = socket.socket(family, kind, proto)
            raw.settimeout(self.timeout)
            try:
                raw.connect(address)
                self.sock = self._context.wrap_socket(raw, server_hostname=self.host)
                return
            except OSError:
                raw.close()
        raise OSError('No reachable provider address')


def exchange(url, method='GET', body=None, headers=None, timeout=100):
    parsed = https_url(url)
    connection = PublicHTTPS(parsed.hostname.encode('idna').decode(), parsed.port or 443,
                             timeout=timeout, context=ssl.create_default_context())
    path = quote(parsed.path or '/', safe="/%:@!$&'()*+,;=-._~")
    if parsed.query:
        path += '?' + quote(parsed.query, safe="=&%:@/?+,-._~")
    try:
        connection.request(method, path, body=body, headers=headers or {})
        response = connection.getresponse()
        if response.status == 451:
            raise ProviderError(UPSTREAM_SAFETY_ERROR)
        if response.status >= 300:
            raise ProviderError(f'上游返回 HTTP {response.status}。请检查渠道地址、密钥、模型或权限')
        data = response.read(MAX_DOWNLOAD + 1)
        if len(data) > MAX_DOWNLOAD:
            raise ProviderError('上游结果超过图片大小限制')
        return data
    except (OSError, http.client.HTTPException) as exc:
        raise ProviderError('与上游连接失败或超时') from exc
    finally:
        connection.close()


def image_bytes(data):
    if not data or len(data) > MAX_DOWNLOAD:
        raise ValueError('图片为空或超过大小限制')
    try:
        with Image.open(io.BytesIO(data), formats=list(MIME)) as image:
            if image.width * image.height > 32_000_000 or getattr(image, 'is_animated', False):
                raise ValueError('请使用单张不超过 3200 万像素的图片')
            kind = image.format
            image.load()
        return data, MIME[kind]
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError) as exc:
        raise ValueError('仅支持有效的 PNG、JPEG 或 WebP 图片') from exc


def uploaded_image(data):
    """Decode and encode uploads; filenames, metadata and appended bytes are never retained."""
    if not data or len(data) > MAX_UPLOAD:
        raise ValueError('每张上传图片不能超过 8 MB')
    _, mime = image_bytes(data)
    kind = {value: key for key, value in MIME.items()}[mime]
    with Image.open(io.BytesIO(data), formats=list(MIME)) as source:
        oriented = ImageOps.exif_transpose(source)
        mode = 'RGBA' if kind != 'JPEG' and ('A' in oriented.getbands() or 'transparency' in oriented.info) else 'RGB'
        converted = oriented.convert(mode)
        clean = Image.frombytes(mode, converted.size, converted.tobytes())
        output = io.BytesIO()
        clean.save(output, format=kind, **({'quality': 95} if kind in {'JPEG', 'WEBP'} else {}))
    result = output.getvalue()
    if len(result) > MAX_DOWNLOAD:
        raise ValueError('处理后的图片超过大小限制，请缩小图片后重试')
    return result, mime


def edit_support(channel):
    if channel['edit'] != 'auto':
        return channel['edit'] == 'yes', '管理员设定'
    if channel['capability']:
        return channel['capability'] == 'yes', '实测结果'
    model = channel['model'].lower().removeprefix('models/')
    protocol = channel['protocol']
    options = json.loads(channel['params'])
    if protocol == 'custom':
        endpoints = json.loads(dict(channel).get('endpoints', '{}'))
        return bool((endpoints.get('edit') or options.get('edit_path')) and options.get('edit_body')), '当前模型的自定义映射'
    if protocol == 'gemini' and (('gemini-' in model and '-image' in model) or model.startswith('nano-banana')):
        return True, '按 Gemini 生图模型推断'
    if protocol == 'images' and (re.search(r'(?:^|[/_-])gpt-image-\d', model) or model == 'dall-e-2'):
        return True, '按 OpenAI 模型推断'
    host = https_url(channel['base_url']).hostname
    if protocol == 'responses' and host == 'api.openai.com' and model.startswith(('gpt-4', 'gpt-5')):
        return True, '按官方 Responses 生图能力推断'
    return False, '尚未确认，请进行测试或手动开启'


def auth_headers(channel):
    if channel['auth'] == 'bearer':
        return {'Authorization': 'Bearer ' + channel['api_key']}
    return {channel['auth']: channel['api_key']}


def parse_json(raw):
    try:
        return json.loads(raw)
    except (ValueError, UnicodeError) as exc:
        raise ProviderError('上游未返回可解析的 JSON') from exc


def post(url, channel, body):
    headers = auth_headers(channel) | {'Content-Type': 'application/json', 'Accept': 'application/json'}
    return parse_json(exchange(url, 'POST', json.dumps(body).encode(), headers))


def image_value(value):
    if not isinstance(value, str) or not value:
        raise ProviderError('上游没有返回图片')
    try:
        if value.startswith('https://'):
            data = exchange(value)
        else:
            encoded = value.partition(',')[2] if value.startswith('data:image/') else value
            data = base64.b64decode(encoded, validate=True)
        return image_bytes(data)
    except (ValueError, binascii.Error) as exc:
        raise ProviderError('上游返回的图片数据无效') from exc


def get_path(value, path):
    try:
        for component in path.split('.'):
            value = value[int(component)] if isinstance(value, list) else value[component]
        return value
    except (KeyError, IndexError, TypeError, ValueError):
        return None


def render(value, replacements):
    if isinstance(value, str):
        return replacements.get(value, value)
    if isinstance(value, list):
        return [render(item, replacements) for item in value]
    if isinstance(value, dict):
        return {key: render(item, replacements) for key, item in value.items()}
    return value


def multipart(fields, source):
    boundary = secrets.token_hex(18)
    data, mimetype = source
    chunks = []
    for key, value in fields.items():
        if isinstance(value, bool):
            value = str(value).lower()
        chunks.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{key}"\r\n\r\n{value}\r\n'.encode())
    chunks.extend([f'--{boundary}\r\nContent-Disposition: form-data; name="image"; filename="reference.{mimetype.split("/")[1]}"\r\nContent-Type: {mimetype}\r\n\r\n'.encode(),
                   data, f'\r\n--{boundary}--\r\n'.encode()])
    return b''.join(chunks), 'multipart/form-data; boundary=' + boundary


def openai_images(channel, prompt, source, size, options, usage, selected, count):
    parameters = options | selected | {'model': channel['model'], 'prompt': prompt, 'n': count}
    if size != 'auto' and ':' not in size:
        parameters['size'] = size
    if source:
        body, mimetype = multipart(parameters, source)
        data = parse_json(exchange(channel_endpoint(channel,'edit'), 'POST', body,
                                   auth_headers(channel) | {'Content-Type': mimetype}))
    else:
        data = post(channel_endpoint(channel,'generate'), channel, parameters)
    record_usage(data, usage,
                 ['usage.input_tokens', 'usage.prompt_tokens'],
                 ['usage.output_tokens', 'usage.completion_tokens'],
                 ['usage.input_tokens_details.cached_tokens', 'usage.prompt_tokens_details.cached_tokens'],
                 ['usage.input_tokens_details.image_tokens', 'usage.prompt_tokens_details.image_tokens'])
    images = []
    for index in range(count):
        value = get_path(data, f'data.{index}.b64_json') or get_path(data, f'data.{index}.url')
        if not value:
            break
        try:
            images.append(image_value(value))
        except ProviderError:
            if not images:
                raise
            break
    if not images:
        raise ProviderError('上游没有返回图片')
    return images


def responses(channel, prompt, source, size, options, usage, selected, count):
    content = [{'type': 'input_text', 'text': prompt}]
    if source:
        content.append({'type': 'input_image', 'image_url': data_url(source)})
    tool = options | selected | {'type': 'image_generation'}
    if size != 'auto' and ':' not in size:
        tool['size'] = size
    data = post(channel_endpoint(channel,'edit' if source else 'generate'), channel, {
        'model': channel['model'], 'input': [{'role': 'user', 'content': content}],
        'tools': [tool], 'tool_choice': {'type': 'image_generation'}, 'store': False,
    })
    record_usage(data, usage,
                 ['usage.input_tokens', 'usage.prompt_tokens'],
                 ['usage.output_tokens', 'usage.completion_tokens'],
                 ['usage.input_tokens_details.cached_tokens', 'usage.prompt_tokens_details.cached_tokens'],
                 ['usage.input_tokens_details.image_tokens', 'usage.prompt_tokens_details.image_tokens'])
    for part in data.get('output', []) if isinstance(data, dict) else []:
        if isinstance(part, dict) and part.get('type') == 'image_generation_call' and part.get('result'):
            return [image_value(part['result'])]
    raise ProviderError('Responses 未返回图片')


def data_url(source):
    return 'data:' + source[1] + ';base64,' + base64.b64encode(source[0]).decode()


def gemini(channel, prompt, source, size, options, usage, selected, count):
    url = channel_endpoint(channel,'edit' if source else 'generate')
    parts = [{'text': prompt}]
    if source:
        parts.append({'inlineData': {'mimeType': source[1], 'data': base64.b64encode(source[0]).decode()}})
    config = options | {'responseModalities': ['IMAGE']}
    if ':' in size:
        level, separator, ratio = size.partition('@')
        config['imageConfig'] = config.get('imageConfig', {}) | {'aspectRatio': ratio if separator else size}
        if separator and not (level == '1K' and channel['model'].lower().startswith('gemini-2.5-')):
            config['imageConfig']['imageSize'] = level
    data = post(url, channel, {'contents': [{'parts': parts}], 'generationConfig': config})
    record_usage(data, usage, 'usageMetadata.promptTokenCount', 'usageMetadata.candidatesTokenCount',
                 'usageMetadata.cachedContentTokenCount', ('usageMetadata.promptTokensDetails', 'IMAGE'))
    for candidate in data.get('candidates', []) if isinstance(data, dict) else []:
        parts = get_path(candidate, 'content.parts') or []
        for part in parts:
            image = get_path(part, 'inlineData.data') or get_path(part, 'inline_data.data')
            if image:
                return [image_value(image)]
    raise ProviderError('Gemini 未返回图片，请核对模型与渠道参数')


def custom(channel, prompt, source, size, config, usage, selected, count):
    mode = 'edit' if source else 'generate'
    substitutions = {'{{prompt}}': prompt, '{{model}}': channel['model'], '{{size}}': size,
                     '{{image_base64}}': base64.b64encode(source[0]).decode() if source else '',
                     '{{image_data_url}}': data_url(source) if source else '', '{{mime_type}}': source[1] if source else ''}
    substitutions.update({'{{'+name+'}}': selected.get(name,'auto') for name in ('quality','output_format','background')})
    path = json.loads(dict(channel).get('endpoints', '{}')).get(mode) or config[mode + '_path']
    url = endpoint(channel['base_url'], path, channel['model'])
    result = post(url, channel, render(config[mode + '_body'], substitutions))
    output_path = config['output']
    if config.get('poll_path'):
        handle = get_path(result, config.get('job_id', 'id'))
        if not isinstance(handle, (str, int)) or not re.fullmatch(r'[A-Za-z0-9._-]{1,160}', str(handle)):
            raise ProviderError('上游未返回有效任务编号')
        poll_path = config['poll_path'].replace('{id}', quote(str(handle), safe=''))
        poll_url = endpoint(channel['base_url'], poll_path, channel['model'])
        for _ in range(50):
            state = get_path(result, config.get('status', 'status'))
            if state == config.get('success', 'succeeded'):
                break
            if state == config.get('failure', 'failed'):
                raise ProviderError('上游生图任务失败')
            time.sleep(2)
            result = parse_json(exchange(poll_url, headers=auth_headers(channel), timeout=12))
        else:
            raise ProviderError('上游异步任务未在时限内完成')
    record_usage(result, usage,
                 config.get('input_tokens_path', 'usage.input_tokens'),
                 config.get('output_tokens_path', 'usage.output_tokens'),
                 config.get('cached_input_tokens_path'), config.get('image_input_tokens_path'))
    return [image_value(get_path(result, output_path))]


def record_usage(data, usage, input_path='usage.input_tokens', output_path='usage.output_tokens',
                 cached_input_path=None, image_input_path=None):
    for label, paths in (('input', input_path), ('output', output_path),
                         ('cached_input', cached_input_path), ('image_input', image_input_path)):
        if paths is None:
            continue
        if isinstance(paths, str) or isinstance(paths, tuple):
            paths = [paths]
        count = None
        for path in paths:
            if isinstance(path, tuple):
                entries = get_path(data, path[0])
                if isinstance(entries, list):
                    amounts = [item.get('tokenCount', item.get('token_count')) for item in entries
                               if isinstance(item, dict) and item.get('modality') == path[1]]
                    if amounts and all(type(amount) is int and 0 <= amount <= 100_000_000 for amount in amounts):
                        count = sum(amounts)
            else:
                count = get_path(data, path)
            if type(count) is int and 0 <= count <= 100_000_000:
                break
            count = None
        if type(count) is int and 0 <= count <= 100_000_000:
            usage[label] = count


def generate(channel, prompt, source=None, size='auto', usage=None, selected=None, count=1):
    options = json.loads(channel['params'])
    adapters = {'images': openai_images, 'responses': responses, 'gemini': gemini, 'custom': custom}
    images = adapters[channel['protocol']](channel, prompt, source, size, options, usage if usage is not None else {}, selected or {}, count)
    return images[0] if count == 1 else images


def list_models(protocol, base, auth, key, path=None):
    parsed = https_url(base)
    if parsed.query or len(base) > 1024 or protocol not in PROTOCOLS or auth not in AUTH:
        raise ValueError('请核对渠道地址、协议和鉴权方式')
    if not key or len(key) > 4096 or any(not 33 <= ord(ch) <= 126 for ch in key):
        raise ValueError('请填写 API Key')
    headers = auth_headers({'auth': auth, 'api_key': key}) | {'Accept': 'application/json'}
    native = protocol == 'gemini'
    token = ''
    candidates = {}
    pattern = re.compile(r'(gpt-image|dall-e|nano[-_ ]?banana|gemini.*image|imagen|flux|seedream|stable.diffusion|ideogram|recraft|grok-imagine|wan.*image)', re.I)
    for _ in range(4 if native else 1):
        query = '?' + urlencode({'pageToken': token}) if token else ''
        url = endpoint(base, path or DEFAULT_ENDPOINTS[protocol]['models'])
        result = parse_json(exchange(url + query, headers=headers, timeout=8))
        if not isinstance(result, dict) or not isinstance(rows := result.get('models' if native else 'data'), list):
            raise ProviderError('上游没有返回可识别的模型目录，可手工填写模型 ID')
        for entry in rows[:500]:
            if not isinstance(entry, dict):
                continue
            model = entry.get('name' if native else 'id')
            if not isinstance(model, str) or not re.fullmatch(r'[A-Za-z0-9._:/-]{1,180}', model):
                continue
            model = model.removeprefix('models/') if native else model
            output = entry.get('output_modalities') or get_path(entry, 'architecture.output_modalities')
            methods = entry.get('supportedGenerationMethods')
            is_image = any(isinstance(item,str) and item.lower() == 'image' for item in output) if isinstance(output,list) else bool(pattern.search(model))
            if native and isinstance(methods,list) and 'generateContent' not in methods:
                is_image = False
            if protocol == 'responses':
                # Model directories do not expose hosted image tool support.
                is_image = bool(re.match(r'^gpt-(4\.1|4o|5)(?:$|[-.])', model))
            candidates[model] = bool(is_image)
        token = result.get('nextPageToken')
        if not native or not isinstance(token,str) or not token or len(token)>1024:
            break
    return [{'id': model, 'image': image} for model,image in sorted(candidates.items(), key=lambda row: (not row[1],row[0]))]


def validate_channel(protocol, base, key, auth, model, edit, options, endpoints=None):
    try:
        parsed = https_url(base)
    except ValueError as exc:
        raise ValueError('请填写有效的上游 HTTPS 基础地址') from exc
    if parsed.query or len(base) > 1024:
        raise ValueError('API 基础地址不能带查询参数')
    if protocol not in PROTOCOLS or auth not in AUTH or edit not in {'auto', 'yes', 'no'}:
        raise ValueError('渠道协议、鉴权或图生图设置无效')
    if not key or len(key) > 4096 or any(not 33 <= ord(ch) <= 126 for ch in key):
        raise ValueError('请提供有效的 API Key')
    if not re.fullmatch(r'[A-Za-z0-9._:/-]{1,180}', model):
        raise ValueError('请填写上游模型 ID')
    if not isinstance(options, dict) or len(json.dumps(options)) > 12000:
        raise ValueError('请求参数必须是 JSON 对象，大小不能超过 12 KB')
    if protocol == 'images' and any(not re.fullmatch(r'[A-Za-z0-9_]{1,64}', name) or not isinstance(value, (str, int, float, bool))
                                    for name, value in options.items()):
        raise ValueError('Images 参数只接受普通字段及字符串、数字或布尔值')
    if protocol == 'gemini' and 'imageConfig' in options and not isinstance(options['imageConfig'], dict):
        raise ValueError('Gemini 的 imageConfig 必须是 JSON 对象')
    if protocol == 'custom':
        endpoints = endpoints or {}
        required = ('generate_body', 'output')
        if any(not options.get(name) for name in required) or not isinstance(options['generate_body'], dict):
            raise ValueError('自定义协议需要生成请求体模板和响应图片字段')
        if not (endpoints.get('generate') or options.get('generate_path')):
            raise ValueError('请填写当前模型的生成请求路径')
        for name in ('generate_path', 'edit_path', 'poll_path'):
            value = options.get(name)
            if value is not None and (not isinstance(value, str) or not re.fullmatch(r'/[A-Za-z0-9_./{}-]{1,240}', value)
                                      or '//' in value or '..' in value):
                raise ValueError('自定义路径只能是当前渠道下的固定相对路径')
        if endpoints.get('edit') or options.get('edit_path'):
            if not isinstance(options.get('edit_body'), dict):
                raise ValueError('填写参考图请求路径时，需要同时配置 edit_body')
        if edit == 'yes' and not (endpoints.get('edit') or options.get('edit_path')):
            raise ValueError('开启自定义参考图生成需要配置该模型的参考图请求路径')
        if options.get('poll_path') and '{id}' not in options['poll_path']:
            raise ValueError('轮询路径需要包含 {id}')
        for name in ('output', 'job_id', 'status', 'success', 'failure', 'input_tokens_path', 'output_tokens_path',
                     'cached_input_tokens_path', 'image_input_tokens_path'):
            if name in options and (not isinstance(options[name], str) or not options[name]):
                raise ValueError('自定义响应路径和状态必须是非空字符串')

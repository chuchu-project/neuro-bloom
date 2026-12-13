// NeuroAmbienceLayers.cs —— 分层环境音 + 交互事件音
//
// 设计要点（改之前先读，别改坏）：
// 1) 雨声不归本组件管。它归 NeuroRainAudio，音量跟 NeuroRain.intensity 走 ——
//    和视觉雨丝共用同一个量，「看得见多少雨就听得见多少雨」天然锁死，不许两头写。
// 2) 晴 / 雨 / 夜三套底床互斥。互斥信号取 NeuroWeather.current（天气档位），
//    **不用 sunlight，也不用 fog**：这两个来自脑电链路，而且 sunlight 还会被
//    strategy/engine.py 的 visual 策略朝目标值拉，和当前天气并不同源。
//    用它们切音景会出现「画面大雨、耳朵却在鸟叫」的穿帮。
//    三个权重各做 2.6 秒平滑（与 NeuroWeather / NeuroRain 同速）＝ 交叉淡化，
//    不需要 AudioMixer Snapshot。
// 3) 全部素材走 Resources.Load。缺任何一条只是那一层静默，绝不抛异常、绝不崩；
//    雨声另有 8 秒程序化噪声作兜底（见 NeuroRainAudio.cs）。
// 4) 自举：RuntimeInitializeOnLoadMethod，不改一键搭建脚本、不改场景文件、
//    不改 NeuroWorldController / NeuroWeather 的任何一行。
// 5) 音频层只读四键与天气档位，不写回、不新增跨端字段，world_params 契约不受影响。
using UnityEngine;

[DefaultExecutionOrder(220)]
public class NeuroAmbienceLayers : MonoBehaviour
{
    public static NeuroAmbienceLayers Instance { get; private set; }

    [Header("总音量（0 = 全静音；对照轮 / 排查时用）")]
    [Range(0f, 1f)] public float masterVolume = 1f;

    [Header("天气交叉淡化时长（与 NeuroWeather / NeuroRain 保持一致）")]
    public float crossfadeSeconds = 2.6f;

    [Header("各层电平上限（素材已配平，这里只是相对比例，别再叠乘）")]
    [Range(0f, 1f)] public float birdsLevel = 0.50f;    // 09 晴天成品底床
    [Range(0f, 1f)] public float streamLevel = 0.10f;   // 10 溪流（手册已降 3dB）
    [Range(0f, 1f)] public float windLevel = 0.12f;     // 02 柔风（手册压到占比 11.6%）
    [Range(0f, 1f)] public float cricketsLevel = 0.14f; // 03 夜虫（稀疏点缀，别加大）
    [Range(0f, 1f)] public float fireflyLevel = 0.22f;  // 04 萤光铃音
    [Range(0f, 1f)] public float crystalLevel = 0.35f;  // 05 水晶共鸣（v2 中频颂钵）
    [Range(0f, 1f)] public float plantLevel = 0.70f;    // 14 种花事件音

    private const string AudioRoot = "Audio/";

    // ---- 平滑后的权重与参数 ----
    private float _wSunny, _wHazy, _wNight;
    private float _crystalTarget;   // 订阅 bridge 拿 world_params.crystal
    private float _crystal;         // 自己平滑，避免直接用未平滑的桥接值
    private float _bloom;           // 直接用 world.Relax（控制器已平滑）

    // ---- 场景引用（全部按类型找，不用 Inspector 拖） ----
    private NeuroWeather _weather;
    private NeuroWorldController _world;
    private NeuroInteraction _interact;
    private BrainBridge _bridge;
    private bool _subscribed;
    private bool _chimeWired;

    // ---- 循环层 ----
    private AudioSource _birds, _stream, _wind, _crickets, _firefly, _crystalSrc;
    // ---- 事件音（PlayOneShot，不打断循环层） ----
    private AudioSource _sfx;
    private AudioClip[] _plantClips;
    private int _plantIndex;

    // ============================================================ 自举
    [RuntimeInitializeOnLoadMethod(RuntimeInitializeLoadType.AfterSceneLoad)]
    private static void Bootstrap() { Ensure(); }

    public static NeuroAmbienceLayers Ensure()
    {
        if (Instance != null) return Instance;
        var go = new GameObject("NB_AmbienceLayers");
        Instance = go.AddComponent<NeuroAmbienceLayers>();
        return Instance;
    }

    private void Awake()
    {
        Instance = this;
        ResolveRefs();
        BuildSources();
    }

    private void OnEnable()
    {
        SubscribeBridge();
    }

    private void OnDisable()
    {
        if (_bridge != null && _subscribed)
        {
            _bridge.OnWorld -= OnWorldMessage;
            _subscribed = false;
        }
    }

    private void OnDestroy()
    {
        if (Instance == this) Instance = null;
    }

    // ============================================================ 搭源
    private void BuildSources()
    {
        _birds = MakeLoop("09_spring_birds_60s", "Birds");
        _stream = MakeLoop("10_stream_60s", "Stream");
        _wind = MakeLoop("02_wind_bed_60s", "Wind");
        _crickets = MakeLoop("03_crickets_night_60s", "Crickets");
        _firefly = MakeLoop("04_fireflies_sparkle_60s", "Firefly");
        _crystalSrc = MakeLoop("05_crystal_hum_30s", "Crystal", true);

        _sfx = NewSource("NB_Ambience_SFX");
        _sfx.loop = false;
        _sfx.playOnAwake = false;
        _sfx.spatialBlend = 0f;
        _sfx.volume = 1f;

        _plantClips = new AudioClip[3];
        _plantClips[0] = Load("14a_plant_pop_C");
        _plantClips[1] = Load("14b_plant_pop_A");
        _plantClips[2] = Load("14c_plant_pop_D");

        int loops = 0;
        AudioSource[] all = { _birds, _stream, _wind, _crickets, _firefly, _crystalSrc };
        for (int i = 0; i < all.Length; i++) if (all[i] != null && all[i].clip != null) loops++;
        int plants = 0;
        for (int i = 0; i < _plantClips.Length; i++) if (_plantClips[i] != null) plants++;
        Debug.Log("[Ambience] 分层环境音就绪：循环层 " + loops + "/6，种花变体 " +
                  plants + "/3；雨声仍由 NeuroRainAudio 驱动");
    }

    private AudioSource MakeLoop(string clipName, string label, bool spatial3D = false)
    {
        var src = NewSource("NB_Layer_" + label);
        var clip = Load(clipName);
        src.clip = clip;
        src.loop = true;
        src.playOnAwake = false;
        src.volume = 0f;             // 从 0 渐入，起播不炸耳朵
        src.dopplerLevel = 0f;
        src.spatialBlend = spatial3D ? 1f : 0f;

        if (spatial3D)
        {
            src.minDistance = 1f;
            src.maxDistance = 24f;
            src.rolloffMode = AudioRolloffMode.Linear;
            // 挂到第一颗水晶上；没找到就留在根节点并退化成 2D（不崩）
            if (_world != null && _world.crystals != null && _world.crystals.Length > 0
                && _world.crystals[0] != null)
                src.transform.SetParent(_world.crystals[0], false);
            else
                src.spatialBlend = 0f;
        }

        if (clip != null) src.Play();
        return src;
    }

    private AudioSource NewSource(string name)
    {
        var go = new GameObject(name);
        go.transform.SetParent(transform, false);
        var src = go.AddComponent<AudioSource>();
        src.priority = 128;
        return src;
    }

    private static AudioClip Load(string clipName)
    {
        var c = Resources.Load<AudioClip>(AudioRoot + clipName);
        if (c == null)
            Debug.LogWarning("[Ambience] 缺素材 Resources/" + AudioRoot + clipName +
                             " —— 该层保持静默，不影响其它层");
        return c;
    }

    // ============================================================ 引用与订阅
    private void ResolveRefs()
    {
        if (_world == null) _world = FindFirstObjectByType<NeuroWorldController>();
        if (_weather == null) _weather = FindFirstObjectByType<NeuroWeather>();
        if (_interact == null) _interact = FindFirstObjectByType<NeuroInteraction>();
        if (_bridge == null) _bridge = FindFirstObjectByType<BrainBridge>();
    }

    private void SubscribeBridge()
    {
        ResolveRefs();
        if (_bridge != null && !_subscribed)
        {
            _bridge.OnWorld += OnWorldMessage;
            _subscribed = true;
        }
    }

    private void OnWorldMessage(WorldMessage m)
    {
        if (m == null || m.world_params == null) return;
        _crystalTarget = Mathf.Clamp01(m.world_params.crystal);
    }

    // ============================================================ 每帧
    private void Update()
    {
        if (!Application.isPlaying) return;
        ResolveRefs();
        SubscribeBridge();
        WireChime();

        // ---- 天气权重：目标是当前档位，2.6 秒平滑 = 三套底床交叉淡化 ----
        // 键盘 1/2/3 或 weather 指令切档时，听感与画面雨丝一起渐变，不跳变。
        var w = _weather != null ? _weather.current : NeuroWeather.WeatherType.Sunny;
        float tSunny = (w == NeuroWeather.WeatherType.Sunny) ? 1f : 0f;
        float tHazy = (w == NeuroWeather.WeatherType.Hazy) ? 1f : 0f;
        float tNight = (w == NeuroWeather.WeatherType.Night) ? 1f : 0f;
        float step = Time.deltaTime / Mathf.Max(0.1f, crossfadeSeconds);
        _wSunny = Mathf.MoveTowards(_wSunny, tSunny, step);
        _wHazy = Mathf.MoveTowards(_wHazy, tHazy, step);
        _wNight = Mathf.MoveTowards(_wNight, tNight, step);

        // ---- 参数：bloom 用控制器已平滑的 Relax；crystal 自己按同速平滑 ----
        _bloom = _world != null ? _world.Relax : 0f;
        _crystal = Mathf.Lerp(_crystal, _crystalTarget,
                              Mathf.Clamp01(Time.deltaTime * 3f));

        float g = Mathf.Clamp01(masterVolume);

        // 晴天：09 是「鸟鸣 + 枝叶晨风 + 空气层」的成品混音，
        // 所以晴天不再叠 02 风（否则两股风打架，手册明写「一个场景只用一套底床」）。
        SetVol(_birds, birdsLevel * _wSunny * g);
        SetVol(_stream, streamLevel * _wSunny * g);

        // 雨 / 夜：风、夜虫、萤光。雨声本体由 NeuroRainAudio 按 rain.intensity 驱动。
        SetVol(_wind, windLevel * (_wHazy * 0.6f + _wNight) * g);
        SetVol(_crickets, cricketsLevel * _wNight * g);
        // 手册：晴天不要叠萤光铃音（两种「魔法音」叠一起会假），故乘 (1 - _wSunny)。
        SetVol(_firefly, fireflyLevel * (1f - _wSunny)
                         * (_wNight + _wHazy * 0.15f)
                         * (0.4f + 0.6f * Mathf.Clamp01(_bloom)) * g);

        // 水晶状态层：^1.5 的心理声学校正，跟画面 crystal 同源，从 0 渐入。
        SetVol(_crystalSrc, crystalLevel *
                            Mathf.Pow(Mathf.Clamp01(_crystal), 1.5f) * g);
    }

    private static void SetVol(AudioSource s, float v)
    {
        if (s != null) s.volume = Mathf.Clamp01(v);
    }

    private void WireChime()
    {
        if (_chimeWired || _interact == null || _interact.chime == null) return;
        if (_interact.chime.clip == null)
            _interact.chime.clip = Load("07_bloom_chime_3s");
        // NeuroInteraction.StartBurst() 里已有 chime.Play()，这里只补 clip，不改那个文件。
        _chimeWired = true;
    }

    // ============================================================ 事件音
    /// <summary>
    /// 种花成功时由 NeuroGarden.TryPlant 调用一次。worldPos 是落点，
    /// 用来把声像放到画面左右（手册：左 −0.8 ~ 右 +0.8）。
    /// 静态方法 + 内部 Ensure：即使自举还没跑，第一次点击也不会丢音。
    /// </summary>
    public static void PlayPlantAt(Vector3 worldPos)
    {
        if (!Application.isPlaying) return;
        var a = Instance != null ? Instance : Ensure();
        if (a != null) a.PlayPlant(worldPos);
    }

    private void PlayPlant(Vector3 worldPos)
    {
        if (_sfx == null || _plantClips == null || _plantClips.Length == 0) return;

        AudioClip clip = null;
        for (int i = 0; i < _plantClips.Length; i++)
        {
            int k = (_plantIndex + i) % _plantClips.Length;
            if (_plantClips[k] != null)
            {
                clip = _plantClips[k];
                _plantIndex = (k + 1) % _plantClips.Length;   // 连续点击轮换，不固定同一个
                break;
            }
        }
        if (clip == null) return;

        float pan = 0f;
        var cam = Camera.main;
        if (cam != null)
        {
            float x = cam.WorldToViewportPoint(worldPos).x;
            pan = Mathf.Clamp((x - 0.5f) * 1.6f, -0.8f, 0.8f);
        }
        _sfx.panStereo = pan;
        _sfx.PlayOneShot(clip, Mathf.Clamp01(plantLevel * masterVolume));
    }
}

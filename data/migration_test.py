#!/usr/bin/env python3
"""Compare Stage vs Prod layer records and the OLD (CRSSA) vs NEW (AWS) ArcGIS data servers.

For every layer ID in STAGE_IDS, one CSV row is written answering:
  1. Is the staging layer pointing at the NEW or OLD data server?           -> stage_server
  2. Does a corresponding production layer exist (with matching UUID)?      -> prod_layer_exists
  3. If so, does the production layer point at the NEW or OLD data server?  -> prod_server
  4. Do queries to the OLD data server work for the layer's arcgis_layers?  -> old_server_works
  5. Do queries to the NEW data server work for the layer's arcgis_layers?  -> new_server_works
     (plus: does the layer metadata JSON differ, and by how much?)         -> metadata_match, metadata_diff_count,
                                                                              metadata_field_diff_count,
                                                                              metadata_added_key_count
  6. Do the responses from the two data servers differ?                     -> responses_match
  7. How much do average response times differ (NEW - OLD)?                 -> old_avg_ms, new_avg_ms, avg_diff_ms

Questions 6 and 7 are only answered when QUERY_TEMPLATES (below) is populated.
"""

import argparse
import csv
import hashlib
import json
import re
import time
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from PIL import Image, ImageChops

# Constants
STAGE = 'https://portal-staging.midatlanticocean.org'
PROD = 'https://portal.midatlanticocean.org'
MP_LAYER_API = '/layers/get_layer_details/'
MP_THEME_API = '/layers/get_theme_details/'
ARC_OLD = 'https://oceandata.rad.rutgers.edu/arcgis/rest/services/'
ARC_NEW = 'https://gis.midatlanticocean.org/gisserver/rest/services/'

SERVER_OLD = 'OLD'
SERVER_NEW = 'NEW'
SERVER_OTHER = 'OTHER'
SERVER_NONE = 'NONE'

REQUEST_TIMEOUT = 30  # seconds

# Keys ignored (at any depth) when comparing OLD vs NEW layer metadata JSON.
IGNORED_METADATA_KEYS = {'currentVersion', 'cimVersion', 'supportedQueryFormats', 'maxRecordCount', 'drawingInfo.renderer.symbol.imageData', 'drawingInfo.renderer.symbol.url'}
# Comma-separated string values compared as unordered sets (e.g. 'Map,Query,Data' == 'Query,Map,Data').
UNORDERED_LIST_KEYS = {'capabilities', 'supportedQueryFormats', 'supportedSpatialRelationships'}
# Maximum number of individual metadata differences listed in a row's notes.
MAX_DIFFS_IN_NOTES = 10  # None = list every difference

# ---------------------------------------------------------------------------
# Data-server comparison queries (answers questions 6 & 7)
#
# Each template is formatted once per arcgis layer id and sent to BOTH the OLD
# and NEW data servers. Available placeholders:
#   {service_url}  - service root, e.g. https://<server>/.../SomeService/MapServer
#   {layer_id}     - a single arcgis layer id from the layer's `arcgis_layers`
#
# Examples (uncomment / replace with your own):
QUERY_TEMPLATES = [
    # "{service_url}/{layer_id}/query?where=1%3D1&returnCountOnly=true&f=json",
    # "{service_url}/{layer_id}/query?where=1%3D1&outFields=*&resultRecordCount=10&orderByFields=OBJECTID&f=json",
    # "{service_url}/export?bbox=-8800000,4400000,-7800000,5200000&bboxSR=3857&size=512,512&layers=show:{layer_id}&format=png&transparent=true&f=image",
    "{service_url}/export?f=image&format=png32&transparent=true&layers=show%3A{layer_id}&DPI=96&size=1024%2C1024&bbox=-8766409.899970295%2C3757032.814272983%2C-7514065.628545967%2C5009377.085697311&bboxSR=3857&imageSR=3857&dpi=90"
]
# Number of times each query is sent to each server when averaging response time.
QUERY_REPEAT = 3
# ---------------------------------------------------------------------------

CSV_FIELDS = [
    'layer_id', 'uuid', 'name', 'theme',
    'stage_server', 'prod_layer_exists', 'prod_server',
    'service_path', 'arcgis_layers',
    'old_server_works', 'new_server_works',
    'metadata_match', 'metadata_diff_count', 'metadata_field_diff_count', 'metadata_added_key_count',
    'responses_match', 'tiles_match', 'tile_diff_pixels', 'old_avg_ms', 'new_avg_ms', 'avg_diff_ms',
    'notes',
]

# LAYER IDS
STAGE_OLD_IDS = [641, 657, 656, 630, 669, 620, 637, 664, 5790, 3665, 613, 610, 644, 645, 636, 643, 660, 635, 604, 603, 602, 667, 666, 650, 652, 655, 654, 651, 668, 633, 659, 653, 615, 614, 607, 618, 640, 639, 638, 649, 647, 648, 662, 642, 616, 609, 608, 624, 646, 621, 634, 617, 606, 625, 623, 622, 619, 612, 611, 605, 658, 1811, 661, 3663, 3664, 3662, 673, 672, 671, 670, 3661, 665, 663, 1810, 3660]
STAGE_NEW_IDS = [3530, 3637, 6350, 3277, 3528, 2685, 3876, 3995, 1773, 674, 747, 1700, 724, 3296, 761, 161, 722, 7355, 723, 731, 7356, 167, 2816, 2817, 2840, 2864, 7361, 7353, 7354, 2820, 3998, 2300, 2818, 2819, 2822, 7362, 7357, 2824, 7358, 3819, 3529, 799, 6077, 6263, 7359, 7360, 3554, 2825, 1774, 1749, 2159, 3827, 1694, 2184, 3621, 3837, 2826, 3575, 2827, 2828, 2829, 7349, 2224, 2293, 3579, 7350, 2251, 2263, 2814, 2832, 2834, 2835, 2836, 2837, 2839, 3612, 2843, 7654, 5485, 5490, 5488, 5489, 689, 1701, 3605, 3606, 2813, 7662, 2237, 4007, 1750, 746, 2239, 1771, 2812, 741, 742, 3607, 3608, 740, 739, 737, 738, 736, 733, 732, 2238, 1735, 2807, 2810, 729, 730, 539, 679, 678, 682, 2241, 1710, 3859, 2672, 1743, 2790, 5262, 2921, 2794, 5476, 5931, 5768, 5553, 5542, 762, 1744, 760, 757, 758, 2791, 756, 754, 752, 751, 5429, 749, 750, 748, 553, 551, 550, 3276, 677, 3279, 5474, 5475, 5473, 5487, 5492, 5491, 5944, 4512, 7378, 4011, 2798, 2799, 3538, 734, 6207, 5544, 5854, 2821, 4928, 1770, 2823, 2809, 2815, 681, 680, 675, 1709, 1711, 2674, 5845, 2781, 2782, 7156, 3820, 3822, 3824, 3865, 3866, 7161, 2841, 3868, 2922, 2845, 5549, 3872, 3873, 3878, 2923, 3870, 3884, 3888, 3889, 3890, 6500, 5885, 5141, 3293, 5853, 5928, 5863, 2197, 2198, 5932, 3591, 3592, 5936, 5925, 5930, 2163, 5927, 6218, 2171, 5929, 3531, 2181, 7655, 2215, 3958, 2219, 2220, 2212, 2213, 2207, 2266, 3965, 3490, 3485, 2290, 3841, 2221, 2214, 3839, 5935, 3836, 3840, 2222, 2223, 2225, 3853, 2226, 5934, 2227, 2228, 2229, 2231, 807, 5933, 5940, 2232, 2234, 5948, 2247, 2248, 2249, 2250, 2235, 2236, 2240, 2262, 1747, 2258, 2260, 2252, 2254, 2255, 2256, 2264, 2265, 2334, 5938, 5937, 2282, 2283, 2335, 5943, 2287, 2273, 2274, 2275, 2276, 2284, 2285, 2286, 2336, 1746, 3959, 2288, 2289, 2291, 2272, 2267, 2268, 2269, 2270, 2271, 2277, 2278, 2279, 2280, 2281, 2332, 809, 4515, 2333, 2344, 2345, 2346, 3973, 3996, 2366, 2367, 2348, 2349, 2342, 2347, 3966, 2678, 5942, 5939, 3835, 5941, 3639, 3967, 3640, 3641, 808, 5947, 3643, 3644, 3968, 7159, 5946, 5223, 5945, 2443, 3969, 554, 4932, 549, 5965, 5970, 5966, 5972, 5967, 5971, 3294, 5969, 5968, 727, 726, 691, 1702, 745, 743, 683, 3521, 3278, 3857, 3970, 801, 810, 806, 820, 814, 805, 803, 690, 4005, 4006, 804, 687, 686, 688, 6886, 802, 720, 4010, 811, 693, 694, 692, 3295, 3297, 718, 719, 716, 3299, 3300, 3301, 3303, 3304, 725, 7379, 7380, 6887, 721, 774, 816, 4001, 7381, 775, 773, 772, 771, 769, 770, 768, 695, 779, 800, 798, 795, 796, 794, 777, 778, 696, 4000, 2354, 685, 813, 812, 3885, 2352, 2353, 2351, 2357, 3298, 2370, 2371, 2355, 2356, 2358, 2359, 2361, 2377, 2379, 2380, 2381, 2372, 2373, 2374, 2376, 2375, 2382, 2369, 2383, 5547, 2405, 2406, 2384, 2392, 2393, 2394, 2395, 2396, 2387, 2388, 2389, 2390, 2397, 2398, 2399, 2400, 2401, 2404, 2391, 2411, 2412, 2410, 2419, 2420, 2421, 2413, 2414, 2415, 2416, 2422, 2423, 2424, 2425, 2431, 1754, 6889, 2417, 2418, 6890, 2432, 2433, 2434, 2435, 2436, 2427, 2428, 2429, 2430, 2448, 2439, 2440, 2438, 2146, 2444, 2445, 2446, 2447, 2449, 2450, 2441, 2442, 5543, 552, 5769, 6896, 544, 3858, 6895, 6897, 5779, 3593, 2257, 764, 759, 2259, 5486, 6899, 5777, 2687, 2261, 2253, 3280, 6901, 6902, 5778, 3563, 6907, 3515, 3523, 2786, 2787, 2788, 2789, 6908, 196, 2924, 6911, 162, 4002, 6912, 546, 4003, 4004, 4008, 4009, 3879, 6915, 6260, 6261, 3631, 3861, 3630, 6262, 3880, 4554, 547, 6922, 6264, 542, 540, 541, 543, 676, 765, 767, 6929, 2706, 766, 735, 763, 6266, 3567, 1712, 3993, 6265, 755, 753, 3994, 3997, 3999, 3589, 728, 135, 2697, 2698, 2671, 2673, 2675, 2666, 2667, 2668, 2669, 2670, 1748, 1751, 1752, 1753, 6930, 2676, 2677, 1736, 1737, 1738, 1739, 1740, 1741, 1742, 3576, 6931, 2680, 2679, 3582, 1775, 1776, 1767, 1769, 3960, 2701, 2702, 2703, 2704, 2705, 2686, 2688, 2689, 2690, 2681, 2684, 2691, 2692, 2693, 2694, 2808, 2844, 2682, 2683, 2797, 2696, 2728, 2699, 2700, 1745, 1699, 1708, 2795, 2796, 2695, 4061, 2800, 2801, 2711, 2712, 2708, 2811, 2806, 2803, 2804, 2805, 2802, 5776, 2230, 2792, 2793, 2856, 2857, 2858, 2859, 2860, 2861, 2862, 2863, 2865, 2846, 2847, 2848, 2849, 2850, 2842, 2851, 2852, 2853, 5774, 2325, 3590, 2920, 2323, 2322, 2929, 2301, 3842, 3505, 3506, 3587, 3846, 3588, 3838, 2303, 3502, 2304, 3600, 3850, 3871, 3883, 2305, 3601, 3875, 5866, 2316, 3585, 3586, 3828, 3845, 2307, 3843, 7382, 3862, 3860, 3844, 3520, 3847, 2308, 3830, 2309, 5211, 3849, 3816, 2364, 3874, 2365, 3818, 3516, 3517, 3518, 3519, 3491, 3492, 3493, 3494, 3486, 3487, 3488, 3496, 3497, 3498, 3499, 5546, 5771, 6073, 3817, 3932, 3522, 3524, 3507, 3508, 5767, 3509, 3500, 3501, 3503, 3513, 3514, 3825, 3555, 3556, 3557, 3558, 3532, 3533, 3525, 3526, 3527, 3535, 3536, 3537, 3539, 3933, 3560, 3561, 5540, 215, 3562, 5772, 3564, 3545, 3546, 3547, 3548, 3549, 3540, 3541, 6346, 3542, 3543, 3550, 5541, 7598, 3551, 3552, 3553, 2925, 2926, 2927, 2928, 2162, 2164, 2165, 2166, 2137, 2138, 2139, 2140, 2141, 2132, 2133, 2134, 2135, 2136, 2142, 2143, 7658, 3495, 2144, 3489, 2145, 3504, 3510, 3511, 5850, 3821, 548, 3534, 7490, 5766, 5874, 2170, 6939, 3934, 5460, 2167, 2168, 2169, 2152, 2153, 2154, 2155, 2156, 2147, 2148, 7495, 7492, 7493, 7491, 7494, 5873, 2149, 2150, 164, 165, 217, 218, 2151, 2157, 216, 219, 137, 2158, 2160, 5545, 138, 139, 2161, 2930, 2931, 5770, 140, 2932, 2933, 2202, 2203, 2205, 2206, 7021, 7018, 7020, 6194, 1376, 6202, 2204, 3655, 3654, 3942, 7029, 6595, 6594, 6750, 324, 532, 2177, 1689, 512, 2178, 5459, 1687, 1688, 1686, 2179, 3512, 3544, 2854, 6888, 2180, 2172, 2173, 2174, 2855, 2175, 2176, 2182, 2208, 2209, 3823, 3559, 2183, 2185, 2186, 3935, 1772, 2830, 2838, 2210, 2211, 2833, 6498, 5240, 2195, 1768, 2831, 4929, 2193, 2192, 2194, 2196, 2187, 2188, 2189, 2190, 2191, 2199, 2200, 2201, 3826, 7165, 3829, 3595, 3596, 3597, 3598, 3599, 3570, 3571, 2218, 3572, 3573, 3574, 3565, 5791, 5224, 4551, 3566, 3568, 3569, 3577, 3578, 3957, 5878, 220, 3602, 3603, 3604, 3580, 3581, 3583, 3584, 3594, 3831, 3832, 3833, 3834, 2242, 2243, 2244, 2245, 2246, 2217, 2216, 5782, 2343, 2368, 2350, 2360, 64, 7651, 2403, 166, 7348, 5784, 5795, 5209, 1680, 507, 5764, 817, 5785, 7652, 7653, 821, 3877, 5783, 818, 2919, 5781, 819, 3881, 5208, 815, 5206, 3848, 2736, 2737, 2738, 2739, 2740, 2713, 2714, 2715, 2707, 2709, 2710, 2716, 2717, 2718, 2719, 2720, 3961, 2741, 2742, 2743, 2744, 2745, 2726, 2727, 2729, 2730, 2721, 2722, 2723, 2724, 2725, 2731, 2732, 2733, 2734, 2735, 3851, 3852, 3854, 3855, 3856, 2776, 2777, 2778, 2779, 2780, 2751, 2752, 2753, 2754, 2755, 2746, 2747, 2748, 2749, 2750, 2756, 2757, 2758, 2759, 2760, 3962, 2783, 2784, 2785, 2766, 2767, 2768, 2769, 2770, 2761, 2762, 2763, 2764, 2765, 2771, 717, 2772, 2773, 2774, 2775, 3863, 3864, 3302, 2324, 2297, 2326, 2298, 2299, 2292, 2294, 2295, 2296, 2302, 776, 3963, 2306, 2327, 2328, 2329, 2330, 2331, 2312, 2313, 2314, 2315, 797, 3635, 3636, 3638, 2310, 2311, 2317, 2318, 2319, 2320, 2321, 3610, 3611, 3613, 3614, 3609, 3615, 3616, 3617, 3618, 3619, 3964, 3642, 3625, 3626, 3627, 3628, 3629, 3620, 3622, 3623, 3624, 3632, 3633, 3634, 3867, 3869, 2362, 2363, 2337, 2339, 2338, 2340, 2341, 3882, 5210, 3886, 5212, 3887, 5213, 2378, 5222, 7338, 1348, 2385, 5214, 2386, 5786, 2407, 5221, 7158, 2408, 60, 6860, 6205, 2463, 2409, 7162, 2233, 2426, 2451, 7664, 7649, 7650, 3940, 1544, 2437, 76, 77, 5205, 5204, 2402, 18, 510, 4058, 4059, 91, 7657, 7660, 7659, 7661, 7656, 7364, 7663, 5901, 6588, 5864, 7665, 5865, 52, 24, 5789, 6483, 6484, 3938, 7384, 5527, 5900, 7160, 5851, 5856, 5852, 5855, 339, 3945, 1691, 1690, 336, 3944, 6925, 6933, 6923, 6928, 6927, 6924, 6926, 6932, 6913, 6917, 6921, 6910, 6916, 6914, 6920, 6919, 6918, 6905, 6909, 6898, 6904, 6903, 6900, 6906, 6893, 6892, 6891, 6894, 6973, 6977, 6981, 6971, 6970, 6976, 6975, 6972, 6974, 6980, 6979, 6978, 6961, 6965, 6969, 6959, 6958, 6964, 6963, 6960, 6962, 6968, 6967, 6966, 6949, 6953, 6957, 6947, 6946, 6952, 6951, 6948, 6950, 6956, 6955, 6954, 6937, 6941, 6945, 6935, 6934, 6940, 6936, 6938, 6944, 6943, 6942, 7025, 7019, 7024, 7023, 7022, 7028, 7027, 7026, 7009, 7013, 7017, 7007, 7006, 7012, 7011, 7008, 7010, 7016, 7015, 7014, 6997, 7001, 7005, 6995, 6994, 7000, 6999, 6996, 6998, 7004, 7003, 7002, 6985, 6989, 6993, 6983, 6982, 6988, 6987, 6984, 6986, 6992, 6991, 6990, 7069, 7073, 7077, 7067, 7066, 7072, 7071, 7068, 7070, 7076, 7075, 7074, 7057, 7061, 7065, 7055, 7054, 7060, 7059, 7056, 7058, 7064, 7063, 7062, 7045, 7049, 7053, 7043, 7042, 7048, 7047, 7044, 7046, 7052, 7051, 7050, 7033, 7037, 7041, 7031, 7030, 7036, 7035, 7032, 7034, 7040, 7039, 7038, 7117, 7121, 7125, 7115, 7114, 7120, 7119, 7116, 7118, 7124, 7123, 7122, 7105, 7109, 7113, 7103, 7102, 7108, 7107, 7104, 7106, 7112, 7111, 7110, 7093, 7097, 7101, 7091, 7090, 7096, 7095, 7092, 7094, 7100, 7099, 7098, 7081, 7085, 7089, 7079, 7078, 7084, 7083, 7080, 7082, 7088, 7087, 7086]
STAGE_IDS = STAGE_OLD_IDS + STAGE_NEW_IDS
PROD_OLD_IDS = [3530, 819, 3637, 814, 3535, 7348, 3876, 2685, 3277, 3995, 3527, 3996, 641, 657, 656, 3528, 3887, 679, 678, 674, 740, 682, 1810, 747, 746, 741, 1700, 716, 718, 724, 1701, 3942, 696, 630, 669, 3296, 3973, 761, 161, 2694, 2695, 5767, 7355, 723, 722, 7356, 731, 7165, 2301, 2816, 2864, 2840, 2817, 7361, 7353, 2821, 2673, 7354, 2818, 2819, 2820, 7362, 7357, 3818, 6262, 2822, 3998, 7358, 2824, 2823, 6077, 7359, 6263, 799, 3529, 3819, 806, 807, 7360, 3958, 3537, 6745, 3554, 2233, 2825, 64, 820, 809, 7338, 620, 2159, 3827, 2815, 2184, 3829, 3621, 5770, 3575, 3837, 2829, 2828, 2827, 2826, 3635, 2133, 3622, 3579, 2293, 5782, 2294, 2224, 2263, 3611, 2834, 2832, 5784, 3610, 2230, 2251, 2839, 2837, 2836, 2835, 2814, 3612, 2843, 2798, 5485, 5490, 5488, 5489, 5487, 5491, 5492, 2813, 2799, 3605, 3606, 5885, 2237, 5783, 3607, 2239, 3608, 5771, 2812, 2238, 3964, 2810, 2807, 2241, 3859, 2672, 5925, 5262, 2675, 2790, 2676, 2677, 5927, 2679, 2921, 2794, 2686, 5855, 5474, 5476, 5475, 5473, 2845, 5931, 5935, 532, 5934, 5553, 5768, 5938, 5541, 5942, 162, 5542, 5928, 6265, 5948, 5209, 2933, 5429, 7364, 5210, 5930, 6266, 5777, 5776, 5940, 4002, 5944, 5781, 6261, 4004, 4512, 2300, 4007, 4009, 1348, 4011, 166, 5772, 734, 3538, 637, 5544, 5854, 1771, 4928, 1770, 2919, 5546, 5545, 5547, 7158, 681, 680, 664, 675, 1773, 1709, 1710, 1711, 3877, 1743, 1744, 2674, 2781, 2782, 2680, 2681, 7161, 3822, 3865, 3824, 3866, 3820, 60, 3868, 3869, 2143, 2922, 2165, 5549, 6260, 2926, 2923, 2138, 2167, 2160, 3870, 3872, 3873, 3878, 2137, 2132, 5224, 2155, 2190, 3881, 3882, 3889, 3884, 3888, 3890, 5786, 2323, 2324, 2325, 6500, 3864, 5214, 137, 5853, 2197, 2198, 5790, 5879, 2142, 2144, 2161, 3591, 3592, 2164, 2162, 2166, 2139, 2140, 2141, 2134, 2135, 2136, 2169, 2152, 2151, 2145, 2148, 2149, 2150, 2189, 2157, 2158, 2163, 2156, 2192, 2193, 2191, 2171, 2177, 2178, 2179, 2172, 2174, 2173, 2176, 2182, 5873, 2183, 2185, 2186, 2181, 2194, 2196, 2199, 3531, 2200, 2201, 3501, 2203, 2188, 2187, 2215, 2205, 2208, 2207, 2209, 2210, 2211, 2212, 2213, 2219, 2220, 2221, 2214, 2216, 2290, 3839, 3485, 3841, 3490, 5866, 3665, 2222, 2223, 2225, 2226, 3836, 139, 3840, 3853, 3660, 2231, 2227, 2228, 2229, 3848, 613, 3826, 3851, 610, 2326, 2327, 196, 6264, 3886, 5213, 2232, 2234, 2292, 2240, 2242, 2243, 2244, 2245, 2246, 2247, 2248, 2249, 2250, 2235, 2236, 2262, 2265, 2264, 2258, 2260, 2252, 2254, 2255, 2256, 2295, 2334, 2296, 2266, 2281, 2283, 2282, 2272, 2267, 2268, 2269, 2270, 2271, 2335, 2277, 2279, 2278, 2280, 2284, 2285, 2286, 2287, 2273, 2274, 2275, 2276, 2337, 2328, 2338, 2329, 2336, 2306, 2288, 2289, 2303, 2297, 2330, 2298, 2299, 2302, 2331, 2304, 2339, 2340, 2305, 2308, 2307, 2321, 2309, 2310, 2311, 2322, 2332, 2317, 2312, 2313, 2314, 2315, 2316, 2318, 2319, 2320, 2333, 2341, 2363, 2350, 2364, 2344, 2365, 2366, 2347, 2342, 2345, 2343, 2346, 2349, 2348, 2367, 3963, 2678, 5779, 5778, 3835, 3638, 5774, 805, 808, 3639, 802, 803, 804, 3640, 3641, 3642, 5785, 3643, 3644, 5208, 3962, 644, 645, 636, 643, 660, 635, 5212, 5222, 5223, 5206, 2443, 3533, 604, 539, 4932, 554, 216, 603, 602, 549, 553, 551, 550, 5965, 5966, 6194, 6202, 7378, 5967, 3655, 3654, 5971, 1376, 667, 666, 727, 726, 5968, 5969, 691, 3294, 5141, 695, 683, 215, 1702, 3970, 745, 743, 742, 737, 738, 736, 3857, 3521, 3278, 5852, 801, 652, 651, 650, 3300, 3301, 3302, 3303, 655, 654, 690, 689, 688, 687, 686, 6886, 685, 668, 3293, 140, 4005, 4006, 4008, 694, 3295, 693, 692, 811, 4010, 810, 3304, 3297, 3968, 3298, 3299, 3960, 4515, 717, 719, 3965, 6887, 7379, 167, 815, 816, 817, 633, 721, 725, 7380, 138, 770, 775, 769, 768, 776, 779, 772, 771, 773, 774, 4001, 7381, 778, 777, 342, 798, 794, 7382, 796, 795, 797, 800, 812, 813, 821, 818, 4000, 3885, 3959, 2353, 2351, 2352, 2357, 2354, 2355, 2356, 2358, 2360, 2359, 2361, 2362, 2383, 2368, 2369, 2370, 3967, 2371, 2376, 2372, 2373, 2379, 2374, 2377, 2375, 2381, 2378, 2380, 2382, 2384, 2385, 2386, 2387, 2388, 2389, 2394, 2390, 2391, 2400, 2392, 2395, 2393, 2398, 2396, 2397, 2399, 2402, 2401, 2403, 2404, 2405, 2406, 2407, 2408, 2409, 2410, 2411, 2412, 2413, 2414, 2419, 2415, 2417, 2416, 2418, 2421, 2420, 2422, 2423, 2424, 6890, 1754, 6889, 2425, 2431, 2426, 2429, 2427, 2428, 2430, 2433, 2432, 2434, 2448, 2435, 2436, 2437, 2438, 2439, 2440, 1747, 1746, 6891, 2146, 2441, 2442, 2444, 2445, 2446, 2447, 2449, 2450, 2451, 2147, 4929, 659, 552, 3854, 5543, 6893, 6894, 3858, 5769, 6896, 6895, 544, 3966, 6897, 1687, 3863, 7384, 218, 6898, 3594, 3593, 764, 3595, 5856, 2257, 759, 6899, 1688, 2259, 3969, 5486, 3961, 2687, 2261, 3280, 2253, 3279, 1689, 2291, 5900, 6900, 6901, 6902, 1691, 3945, 336, 3944, 3933, 6903, 6905, 6904, 3563, 6907, 6906, 3515, 3550, 1686, 2789, 6908, 3523, 2788, 2787, 2786, 164, 6909, 2924, 165, 6910, 6911, 3524, 5211, 546, 6912, 3509, 2925, 3879, 3507, 3508, 3536, 6914, 6915, 3496, 3498, 3516, 3488, 3630, 3861, 3547, 3549, 3631, 3522, 6916, 3546, 3548, 653, 3852, 6917, 6918, 3855, 3856, 3880, 6919, 6921, 6920, 4554, 4061, 7598, 4060, 547, 5221, 6922, 615, 614, 607, 618, 6923, 640, 639, 638, 649, 647, 648, 662, 6924, 6925, 6926, 542, 541, 540, 543, 642, 616, 609, 608, 624, 646, 621, 634, 676, 3276, 677, 1694, 617, 606, 625, 623, 622, 619, 612, 611, 605, 765, 739, 733, 732, 729, 730, 766, 6928, 767, 6929, 2706, 735, 760, 756, 752, 4003, 763, 762, 758, 757, 755, 754, 753, 751, 749, 750, 748, 1712, 3993, 3553, 3564, 3551, 3552, 3570, 3571, 3565, 3567, 3569, 3589, 728, 3994, 3997, 2732, 3999, 2736, 2733, 2734, 2735, 2739, 2737, 2738, 2740, 2741, 2742, 2743, 2744, 2745, 2746, 2747, 2748, 2749, 2751, 2750, 1750, 1753, 2760, 1748, 6930, 1752, 1751, 1735, 1736, 1737, 1738, 1741, 1739, 1740, 1742, 2761, 2762, 3576, 3577, 3578, 3573, 3581, 3602, 3603, 6931, 3604, 3580, 3582, 1775, 1776, 1767, 1769, 3613, 3614, 3609, 3615, 3616, 3617, 3618, 3619, 3634, 3636, 3626, 3627, 3628, 3629, 3620, 3623, 3624, 3632, 3633, 2844, 2808, 2667, 2670, 2666, 2668, 2669, 2671, 2705, 2726, 2727, 2682, 2683, 2684, 2797, 2702, 2703, 2688, 2704, 2690, 2689, 2693, 2691, 2692, 2696, 2697, 2728, 2698, 658, 1811, 3561, 2729, 1745, 2699, 2700, 2701, 2796, 2795, 1699, 1708, 2707, 2711, 2708, 661, 2811, 2801, 2800, 2709, 2710, 2712, 2806, 2713, 2724, 2805, 2714, 2718, 2715, 2716, 2721, 2717, 2804, 2803, 2802, 2719, 2720, 2723, 2722, 2725, 2730, 2731, 2752, 2783, 2809, 2784, 2763, 2754, 2753, 2764, 2765, 2766, 2755, 2785, 2791, 2758, 2756, 2757, 2759, 2774, 2771, 2767, 2768, 2769, 2772, 2770, 2773, 2778, 2775, 2777, 2776, 2779, 2780, 2842, 2793, 2792, 2852, 2853, 2851, 2850, 2848, 2849, 2847, 2846, 2865, 2863, 2862, 2861, 2860, 2859, 2858, 2857, 2856, 2927, 2928, 2931, 2930, 2932, 2920, 2168, 2153, 3590, 3625, 2929, 3596, 3597, 3833, 3834, 3506, 3838, 3842, 3846, 3587, 3588, 3505, 3500, 3562, 3503, 3598, 3502, 3850, 3867, 3871, 3599, 3600, 3831, 3663, 3832, 3883, 3875, 3532, 3601, 3519, 3514, 3491, 3492, 3493, 3494, 3486, 3487, 3555, 3556, 3585, 3664, 3586, 3518, 3557, 3539, 3545, 3540, 3541, 3542, 3543, 3558, 3517, 3526, 3560, 3860, 3862, 3828, 3843, 3845, 3844, 3662, 3520, 3513, 3847, 3830, 3849, 7159, 3816, 3874, 341, 7162, 673, 672, 671, 512, 670, 339, 6073, 217, 720, 219, 3817, 6674, 6675, 6676, 6670, 6671, 6672, 6669, 6677, 6673, 6350, 6346, 7160, 6498, 6595, 6746, 6747, 3938, 3495, 6594, 3489, 3497, 3499, 3932, 3504, 3510, 3511, 5850, 3821, 3825, 548, 324, 3534, 3525, 5540, 5874, 7490, 5766, 3934, 7349, 5851, 7350, 7493, 2170, 7491, 2154, 3661, 5459, 5460, 6750, 665, 663, 6939, 6938, 6936, 6933, 6932, 6937, 6935, 6934, 6943, 6944, 6942, 6940, 6946, 6941, 6945, 6950, 6954, 6949, 6953, 6947, 6951, 6952, 6948, 6961, 6959, 6958, 6960, 6957, 6956, 6955, 6965, 6964, 6963, 6962, 6968, 6967, 6966, 6973, 6971, 6970, 6975, 6972, 6974, 6969, 6983, 6982, 6977, 6981, 6976, 6980, 6979, 6978, 6990, 6989, 6988, 6987, 6986, 6985, 6984, 6992, 6991, 6998, 6997, 6996, 6995, 6994, 6993, 7005, 7004, 7003, 7002, 7001, 7000, 6999, 7009, 7007, 7006, 7012, 7011, 7008, 7010, 7019, 7018, 7017, 7013, 7016, 7015, 7014, 7021, 7020, 2202, 7024, 7027, 7026, 7025, 7022, 7023, 2204, 7032, 7031, 7030, 7029, 7028, 7034, 7033, 7041, 7040, 2206, 7039, 7038, 7037, 7036, 7035, 7042, 2180, 7048, 7049, 7047, 7046, 7045, 7044, 7043, 7052, 7053, 7051, 7050, 7057, 7055, 7054, 7056, 2175, 7061, 7060, 7059, 7064, 7058, 7063, 7062, 7065, 7071, 7070, 7069, 7068, 7067, 7066, 7074, 7072, 7079, 7078, 7077, 7076, 7075, 7073, 7086, 7084, 7085, 7083, 7082, 7081, 7080, 7089, 7087, 7093, 7094, 7091, 7090, 7092, 7088, 7100, 7101, 7099, 7098, 7096, 7097, 7095, 7105, 7103, 7108, 7102, 7104, 7107, 7106, 7109, 7113, 7112, 7111, 7110, 7114, 7115, 7117, 7116, 7123, 7120, 7122, 7121, 7118, 7119, 6927, 6913, 6892, 6888, 7124, 7125, 3544, 2854, 3512, 2855, 2841, 1774, 3823, 2838, 1772, 3559, 2830, 1749, 2833, 3935, 2195, 5240, 2831, 1768, 5527, 3572, 3574, 3566, 3568, 3957, 3583, 3584, 2218, 2217, 5791, 135, 4551, 5878, 5932, 5936, 5929, 5933, 5937, 5943, 5939, 5941, 5947, 5946, 5945, 5970, 5972, 1690, 7495, 7492, 7494]
PROD_NEW_IDS = [7665, 7654, 7662, 7651, 3940, 6207, 18, 4058, 5795, 6860, 7664, 5845, 510, 7652, 7653, 7660, 5901, 6588, 5863, 4059, 7650, 2463, 76, 1680, 507, 5764, 7649, 7156, 91, 7657, 7661, 7663, 5864, 24, 6218, 1544, 5865, 7655, 7656, 5789, 7658, 220, 6484, 5205, 7659, 6205, 6483, 52, 77, 5204]
PROD_IDS = PROD_OLD_IDS + PROD_NEW_IDS


def fetch(url):
    """Return (status, body_bytes, content_type, elapsed_seconds, error_str)."""
    start = time.perf_counter()
    try:
        req = Request(url, headers={'User-Agent': 'mp-layers-migration-test'})
        with urlopen(req, timeout=REQUEST_TIMEOUT) as response:
            body = response.read()
            return (response.status, body, response.headers.get('Content-Type', ''),
                    time.perf_counter() - start, None)
    except HTTPError as e:
        return e.code, b'', '', time.perf_counter() - start, f"HTTP {e.code}"
    except Exception as e:
        return None, b'', '', time.perf_counter() - start, str(e)


def fetch_json(url):
    """Return (status, data_or_None, error_str)."""
    status, body, _, _, error = fetch(url)
    if error:
        return status, None, error
    try:
        return status, json.loads(body), None
    except ValueError as e:
        return status, None, f"invalid JSON: {e}"


def classify_server(url):
    if not url:
        return SERVER_NONE
    lowered = url.lower()
    if ARC_OLD.lower() in lowered:
        return SERVER_OLD
    if ARC_NEW.lower() in lowered:
        return SERVER_NEW
    return SERVER_OTHER


def service_path(url):
    """Path relative to the data server root, trimmed to the service (…/MapServer)."""
    if not url:
        return ''
    path = re.sub(re.escape(ARC_OLD), '', url, flags=re.I)
    path = re.sub(re.escape(ARC_NEW), '', path, flags=re.I)
    path = re.sub(r'(?i)(MapServer|FeatureServer|ImageServer|VectorTileServer).*$', r'\1', path)
    return path.rstrip('/')


def parse_arcgis_layers(value):
    if value is None or str(value).strip() == '':
        return []
    return [part.strip() for part in str(value).split(',') if part.strip()]


def get_theme_name(stage_data, themes_cache):
    parent = stage_data.get('parent') or {}
    theme_id = parent.get('id') if isinstance(parent, dict) else None
    if theme_id is None:
        return ''
    if theme_id not in themes_cache:
        _, data, error = fetch_json(f"{STAGE}{MP_THEME_API}{theme_id}")
        themes_cache[theme_id] = data.get('name', '') if data and not error else f"{theme_id} (unknown)"
    return themes_cache[theme_id]


def arcgis_layer_metadata(service_url, arcgis_layer_id):
    """Return (works, metadata, error). A layer 'works' if its metadata is 200 JSON without an 'error' key."""
    url = f"{service_url}/{arcgis_layer_id}?f=json"
    status, data, error = fetch_json(url)
    if error:
        return False, None, error
    if status != 200 or not isinstance(data, dict) or 'error' in data:
        msg = data.get('error', {}).get('message') if isinstance(data, dict) else None
        return False, None, msg or f"HTTP {status}"
    return True, data, None


def _keyed_by_name(items):
    """Lists like `fields` are matched by 'name' so reordering isn't reported as a difference."""
    if items and all(isinstance(i, dict) and 'name' in i for i in items):
        names = [i['name'] for i in items]
        if len(set(names)) == len(names):
            return dict(zip(names, items))
    return None


def _as_set(value):
    return {part.strip() for part in value.split(',') if part.strip()}


def _short(value, limit=60):
    text = repr(value)
    return text if len(text) <= limit else text[:limit] + '...'


def json_diff(old, new, path=''):
    """Compare two JSON values (key order ignored).

    Returns a list of (is_added_key, description) tuples. is_added_key is True when a
    dict key exists only on NEW, which usually just means the newer ArcGIS version reports
    extra properties. Everything else (changed values, keys missing on NEW, list
    entries such as fields present on only one side) counts as a real difference.
    """
    if isinstance(old, dict) and isinstance(new, dict):
        diffs = []
        for key in sorted(set(old) | set(new), key=str):
            if key in IGNORED_METADATA_KEYS:
                continue
            sub_path = f"{path}.{key}" if path else str(key)
            if key not in new:
                diffs.append((False, f"{sub_path}: only on OLD"))
            elif key not in old:
                diffs.append((True, f"{sub_path}: only on NEW"))
            elif key in UNORDERED_LIST_KEYS and isinstance(old[key], str) and isinstance(new[key], str):
                if _as_set(old[key]) != _as_set(new[key]):
                    diffs.append((False, f"{sub_path}: {_short(old[key])} -> {_short(new[key])}"))
            else:
                diffs.extend(json_diff(old[key], new[key], sub_path))
        return diffs
    if isinstance(old, list) and isinstance(new, list):
        old_keyed, new_keyed = _keyed_by_name(old), _keyed_by_name(new)
        if old_keyed is None or new_keyed is None:
            old_keyed, new_keyed = dict(enumerate(old)), dict(enumerate(new))
        diffs = []
        for key in sorted(set(old_keyed) | set(new_keyed)):
            sub_path = f"{path}[{key}]"
            if key not in new_keyed:
                diffs.append((False, f"{sub_path}: only on OLD"))
            elif key not in old_keyed:
                diffs.append((False, f"{sub_path}: only on NEW"))
            else:
                diffs.extend(json_diff(old_keyed[key], new_keyed[key], sub_path))
        return diffs
    if old != new:
        return [(False, f"{path}: {_short(old)} -> {_short(new)}")]
    return []


def summarize(results):
    """Collapse a list of booleans into YES / NO / PARTIAL."""
    if not results:
        return ''
    if all(results):
        return 'YES'
    if not any(results):
        return 'NO'
    return 'PARTIAL'


def normalized_digest(body, content_type):
    if 'json' in content_type.lower():
        try:
            body = json.dumps(json.loads(body), sort_keys=True).encode()
        except ValueError:
            pass
    return hashlib.sha256(body).hexdigest()


def _decode_image(body):
    # Premultiplying alpha zeroes RGB on fully transparent pixels, so hidden colour values don't count as differences.
    return Image.open(BytesIO(body)).convert('RGBa').convert('RGBA')


def image_pixel_diff(old_body, new_body):
    """Return the number of pixels that differ between two encoded images.

    Images of different sizes are counted as entirely different (the larger pixel count).
    """
    old_img, new_img = _decode_image(old_body), _decode_image(new_body)
    if old_img.size != new_img.size:
        return max(old_img.size[0] * old_img.size[1], new_img.size[0] * new_img.size[1])
    diff = ImageChops.difference(old_img, new_img)
    if diff.getbbox() is None:
        return 0
    # Max channel difference per pixel; histogram bucket 0 holds the identical pixels.
    per_pixel = ImageChops.lighter(ImageChops.lighter(diff.getchannel('R'), diff.getchannel('G')),
                                   ImageChops.lighter(diff.getchannel('B'), diff.getchannel('A')))
    return old_img.size[0] * old_img.size[1] - per_pixel.histogram()[0]


def compare_queries(old_service, new_service, arcgis_layer_ids, notes):
    """Run QUERY_TEMPLATES against both servers.

    Image responses are compared pixel-by-pixel; everything else by (normalized) checksum.
    Returns (match, old_avg_ms, new_avg_ms, tiles_match, tile_diff_pixels).
    """
    old_times, new_times, matches, tile_matches = [], [], [], []
    tile_diff_pixels = 0
    for arcgis_layer_id in arcgis_layer_ids:
        for template in QUERY_TEMPLATES:
            responses = {}
            for label, service, times in (('OLD', old_service, old_times), ('NEW', new_service, new_times)):
                url = template.format(service_url=service, layer_id=arcgis_layer_id)
                for _ in range(QUERY_REPEAT):
                    status, body, ctype, elapsed, error = fetch(url)
                    if error or status != 200:
                        notes.append(f"{label} query failed ({error or status}): {url}")
                        break
                    times.append(elapsed)
                    responses[label] = (body, ctype.lower())
            if len(responses) != 2:
                continue

            query = template.format(service_url='', layer_id=arcgis_layer_id)
            (old_body, old_ctype), (new_body, new_ctype) = responses['OLD'], responses['NEW']
            old_is_image, new_is_image = old_ctype.startswith('image/'), new_ctype.startswith('image/')
            if old_is_image or new_is_image:
                if not (old_is_image and new_is_image):
                    notes.append(f"tile response type differs ({old_ctype} -> {new_ctype}): {query}")
                    tile_matches.append(False)
                    matches.append(False)
                    continue
                try:
                    differing = image_pixel_diff(old_body, new_body)
                except Exception as e:
                    notes.append(f"could not decode tile ({e}): {query}")
                    tile_matches.append(False)
                    matches.append(False)
                    continue
                tile_diff_pixels += differing
                tile_matches.append(differing == 0)
                matches.append(differing == 0)
                if differing:
                    notes.append(f"map tile differs by {differing} pixels: {query}")
            else:
                same = normalized_digest(old_body, old_ctype) == normalized_digest(new_body, new_ctype)
                matches.append(same)
                if not same:
                    notes.append(f"responses differ: {query}")

    def avg_ms(times):
        return round(sum(times) / len(times) * 1000, 1) if times else ''

    return (summarize(matches), avg_ms(old_times), avg_ms(new_times),
            summarize(tile_matches), tile_diff_pixels if tile_matches else '')


def check_layer(layer_id, themes_cache):
    notes = []
    row = {field: '' for field in CSV_FIELDS}
    row['layer_id'] = layer_id

    # Q1: Stage server
    _, stage_data, error = fetch_json(f"{STAGE}{MP_LAYER_API}{layer_id}")
    if error or not isinstance(stage_data, dict):
        row['notes'] = f"STAGE fetch failed: {error}"
        return row
    stage_url = stage_data.get('url')
    row['uuid'] = stage_data.get('uuid', '')
    row['name'] = stage_data.get('name', '')
    row['theme'] = get_theme_name(stage_data, themes_cache)
    row['stage_server'] = classify_server(stage_url)

    # Q2 & Q3: Prod layer with matching UUID, and its server
    prod_status, prod_data, error = fetch_json(f"{PROD}{MP_LAYER_API}{layer_id}")
    if prod_status == 404:
        row['prod_layer_exists'] = 'NO'
    elif error or not isinstance(prod_data, dict):
        row['prod_layer_exists'] = 'ERROR'
        notes.append(f"PROD fetch failed: {error}")
    elif prod_data.get('uuid') != row['uuid']:
        row['prod_layer_exists'] = 'UUID_MISMATCH'
        notes.append(f"PROD uuid is {prod_data.get('uuid')}")
    else:
        row['prod_layer_exists'] = 'YES'
        row['prod_server'] = classify_server(prod_data.get('url'))

    # Q4 & Q5: Does each arcgis layer respond on OLD / NEW?
    if row['stage_server'] not in (SERVER_OLD, SERVER_NEW):
        notes.append(f"stage url not on a known data server: {stage_url}")
        row['notes'] = '; '.join(notes)
        return row

    path = service_path(stage_url)
    row['service_path'] = path
    old_service = ARC_OLD + path
    new_service = ARC_NEW + path

    arcgis_layer_ids = parse_arcgis_layers(stage_data.get('arcgis_layers'))
    if not arcgis_layer_ids:
        arcgis_layer_ids = ['0']
        notes.append("no arcgis_layers set; assumed 0")
    row['arcgis_layers'] = ','.join(arcgis_layer_ids)

    old_results, new_results, metadata_matches = [], [], []
    diff_count = field_diff_count = added_key_count = 0
    for arcgis_layer_id in arcgis_layer_ids:
        metadata = {}
        for label, service, results in (('OLD', old_service, old_results), ('NEW', new_service, new_results)):
            ok, data, err = arcgis_layer_metadata(service, arcgis_layer_id)
            results.append(ok)
            metadata[label] = data
            if not ok:
                notes.append(f"{label} layer {arcgis_layer_id} failed: {err}")

        # Compare layer metadata JSON between OLD and NEW
        if metadata['OLD'] is not None and metadata['NEW'] is not None:
            all_diffs = json_diff(metadata['OLD'], metadata['NEW'])
            diffs = [text for is_added, text in all_diffs if not is_added]
            added_key_count += len(all_diffs) - len(diffs)
            metadata_matches.append(not diffs)
            diff_count += len(diffs)
            field_diff_count += sum(1 for d in diffs if d.startswith(('fields[', 'fields:')))
            if diffs:
                shown = diffs[:MAX_DIFFS_IN_NOTES]
                more = f" (+{len(diffs) - len(shown)} more)" if len(diffs) > len(shown) else ''
                notes.append(f"layer {arcgis_layer_id} metadata changed (OLD -> NEW): {' | '.join(shown)}{more}")
    row['old_server_works'] = summarize(old_results)
    row['new_server_works'] = summarize(new_results)
    row['metadata_match'] = summarize(metadata_matches)
    if metadata_matches:
        row['metadata_diff_count'] = diff_count
        row['metadata_field_diff_count'] = field_diff_count
        row['metadata_added_key_count'] = added_key_count

    # Q6 & Q7: Compare query responses and timings (requires QUERY_TEMPLATES)
    if QUERY_TEMPLATES:
        working_ids = [lid for lid, o, n in zip(arcgis_layer_ids, old_results, new_results) if o and n]
        if working_ids:
            match, old_avg, new_avg, tiles_match, tile_diff_pixels = compare_queries(
                old_service, new_service, working_ids, notes)
            row['responses_match'] = match
            row['tiles_match'] = tiles_match
            row['tile_diff_pixels'] = tile_diff_pixels
            row['old_avg_ms'] = old_avg
            row['new_avg_ms'] = new_avg
            if old_avg != '' and new_avg != '':
                row['avg_diff_ms'] = round(new_avg - old_avg, 1)

    row['notes'] = '; '.join(notes)
    return row


def main() -> int:
    parser = argparse.ArgumentParser(description="Run Stage/Prod and OLD/NEW data server migration tests.")
    parser.add_argument('-o', '--output', default='migration_test_results.csv', help="CSV output path")
    parser.add_argument('-w', '--workers', type=int, default=8, help="Number of layers checked in parallel")
    parser.add_argument('-l', '--limit', type=int, help="Only check the first N stage layer IDs (for testing)")
    parser.add_argument('--ids', type=int, nargs='+', help="Only check these layer IDs")
    args = parser.parse_args()

    layer_ids = args.ids or STAGE_IDS
    if args.limit:
        layer_ids = layer_ids[:args.limit]
    total = len(layer_ids)

    themes_cache = {}
    rows = []
    with ThreadPoolExecutor(max_workers=args.workers) as executor:
        for index, row in enumerate(executor.map(lambda lid: check_layer(lid, themes_cache), layer_ids), 1):
            rows.append(row)
            if index % 50 == 0 or index == total:
                print(f"checked {index} of {total} layers")

    with open(args.output, 'w', newline='') as csv_file:
        writer = csv.DictWriter(csv_file, fieldnames=CSV_FIELDS)
        writer.writeheader()
        writer.writerows(rows)
    print(f"Wrote {len(rows)} rows to {args.output}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())

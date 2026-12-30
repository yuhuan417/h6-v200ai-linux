// SPDX-License-Identifier: GPL-2.0-only
/*
 * H6 V200-AI CPU 时钟降频温控。
 *
 * 本板 vdd-cpu 为固定稳压，不用 PMIC 调压；本模块只通过 CPU 时钟驱动调频。
 * 频率档位优先取自 DTB cpu@0 的 operating-points-v2（子节点 opp-hz），
 * 解析失败时回退 5 档已验证稳定表；不访问 PMIC、不改电压。
 *
 * CPUFREQ_IS_COOLING_DEV 把 policy 注册为 cpufreq-cpu0 cooling device，
 * 由 DTB cpu-thermal 的 trips 与 cooling-maps 驱动。模块不做 CPU hotplug。
 * DTB 已配置非零 polling-delay 时使用温区原生轮询；只有新旧 DTB 都为 0
 * 时才启用模块内置的 1 秒回退轮询。
 */
#include <linux/clk.h>
#include <linux/cpu.h>
#include <linux/cpufreq.h>
#include <linux/cpumask.h>
#include <linux/kernel.h>
#include <linux/module.h>
#include <linux/of.h>
#include <linux/slab.h>
#include <linux/sort.h>
#include <linux/thermal.h>
#include <linux/workqueue.h>

#define V200AI_FALLBACK_LATENCY_NS	244144U
#define V200AI_TRANSITION_DELAY_US	10000U
#define V200AI_CCU_CLK_AXI		22U
#define V200AI_BSP_AXI_DIV		3U
#define V200AI_BSP_MAX_KHZ		1080000U
#define V200AI_SAFE_AXI_DIV2_MAX_KHZ	888000U

static struct clk *cpu_clk;
static struct cpufreq_frequency_table *v200ai_table;
static unsigned int v200ai_nr;
static unsigned long ceiling_hz;
static unsigned int transition_latency_ns;
static bool fallback_polling;
static bool axi_div3_ok;
static unsigned long axi_before_khz;
static unsigned long axi_after_khz;

static unsigned int max_freq_khz;
module_param(max_freq_khz, uint, 0444);
MODULE_PARM_DESC(max_freq_khz,
		 "Optional CPU frequency ceiling in kHz (0 = no extra limit)");

/* BSP petrel-p1 的 5 档已验证稳定频率（动态切频 + 突发 I/O 通过），均为 24 MHz 整数倍。 */
static const u64 bsp_opps_hz[] = {
	480000000ULL,
	720000000ULL,
	816000000ULL,
	888000000ULL,
	1080000000ULL,
};

static int v200ai_cmp_u64(const void *a, const void *b)
{
	u64 lhs = *(const u64 *)a;
	u64 rhs = *(const u64 *)b;

	return (lhs > rhs) - (lhs < rhs);
}

static int v200ai_read_dt_opps(struct device_node *cpu_np, u64 **out,
			       int *count)
{
	struct device_node *opp_table, *child;
	u64 *list;
	int n = 0, nchild, i, w;

	opp_table = of_parse_phandle(cpu_np, "operating-points-v2", 0);
	if (!opp_table)
		return -ENOENT;

	nchild = of_get_child_count(opp_table);
	if (nchild <= 0) {
		of_node_put(opp_table);
		return -ENOENT;
	}

	list = kcalloc(nchild, sizeof(*list), GFP_KERNEL);
	if (!list) {
		of_node_put(opp_table);
		return -ENOMEM;
	}

	for_each_child_of_node(opp_table, child) {
		u64 hz;

		if (!of_property_read_u64(child, "opp-hz", &hz) && n < nchild)
			list[n++] = hz;
	}
	of_node_put(opp_table);

	if (!n) {
		kfree(list);
		return -ENOENT;
	}

	sort(list, n, sizeof(*list), v200ai_cmp_u64, NULL);
	for (i = 0, w = 0; i < n; i++) {
		if (w == 0 || list[i] != list[w - 1])
			list[w++] = list[i];
	}

	*out = list;
	*count = w;
	return 0;
}

static int v200ai_build_table(struct device_node *cpu_np)
{
	struct cpufreq_frequency_table *table;
	u64 *list = NULL;
	int n = 0, ret, i, valid = 0;
	unsigned int effective_max_khz;

	ret = v200ai_read_dt_opps(cpu_np, &list, &n);
	if (ret) {
		if (ret == -ENOMEM)
			return ret;
		pr_info("v200ai-cpufreq: DTB OPP table unavailable (%d), using BSP fallback\n",
			ret);
		n = ARRAY_SIZE(bsp_opps_hz);
		list = kmemdup(bsp_opps_hz, n * sizeof(*list), GFP_KERNEL);
		if (!list)
			return -ENOMEM;
	}

	table = kcalloc(n + 1, sizeof(*table), GFP_KERNEL);
	if (!table) {
		kfree(list);
		return -ENOMEM;
	}

	effective_max_khz = V200AI_BSP_MAX_KHZ;
	if (max_freq_khz && max_freq_khz < effective_max_khz)
		effective_max_khz = max_freq_khz;
	if (!axi_div3_ok && effective_max_khz > V200AI_SAFE_AXI_DIV2_MAX_KHZ)
		effective_max_khz = V200AI_SAFE_AXI_DIV2_MAX_KHZ;

	for (i = 0; i < n; i++) {
		unsigned long rate_hz = (unsigned long)list[i];
		unsigned int khz;
		long rounded;

		if (!rate_hz || rate_hz % 1000) {
			pr_warn("v200ai-cpufreq: ignore invalid OPP %llu Hz\n",
				(unsigned long long)list[i]);
			continue;
		}
		khz = (unsigned int)(rate_hz / 1000);
		if (khz > effective_max_khz)
			continue;
		rounded = clk_round_rate(cpu_clk, rate_hz);
		if (rounded != (long)rate_hz) {
			pr_warn("v200ai-cpufreq: clock cannot round to %u kHz (got %ld)\n",
				khz, rounded);
			continue;
		}
		table[valid].frequency = khz;
		table[valid].driver_data = valid;
		valid++;
	}
	kfree(list);

	if (!valid) {
		pr_err("v200ai-cpufreq: no valid CPU frequency entry\n");
		kfree(table);
		return -EINVAL;
	}

	table[valid].frequency = CPUFREQ_TABLE_END;
	v200ai_table = table;
	v200ai_nr = valid;
	ceiling_hz = (unsigned long)table[valid - 1].frequency * 1000UL;
	return 0;
}

static unsigned int v200ai_get_transition_latency(struct device_node *cpu_np)
{
	u32 latency_ns;

	if (!of_property_read_u32(cpu_np, "clock-latency-ns", &latency_ns) &&
	    latency_ns)
		return latency_ns;
	return V200AI_FALLBACK_LATENCY_NS;
}

static struct clk *v200ai_get_axi_clk(struct device_node *cpu_np)
{
	struct of_phandle_args clkspec;
	struct clk *axi_clk;
	int ret;

	ret = of_parse_phandle_with_args(cpu_np, "clocks", "#clock-cells", 0,
					 &clkspec);
	if (ret)
		return ERR_PTR(ret);

	if (clkspec.args_count < 1) {
		of_node_put(clkspec.np);
		return ERR_PTR(-EINVAL);
	}

	clkspec.args[0] = V200AI_CCU_CLK_AXI;
	axi_clk = of_clk_get_from_provider(&clkspec);
	of_node_put(clkspec.np);

	return axi_clk;
}

static void v200ai_configure_axi(struct device_node *cpu_np)
{
	struct clk *axi_clk;
	unsigned long cur_cpux, cur_cpux_after;
	unsigned long before, after;
	int ret = 0;

	axi_div3_ok = false;
	axi_clk = v200ai_get_axi_clk(cpu_np);
	if (IS_ERR(axi_clk)) {
		pr_warn("v200ai-cpufreq: cannot get CLK_AXI (%ld); clamping max to %u kHz\n",
			PTR_ERR(axi_clk), V200AI_SAFE_AXI_DIV2_MAX_KHZ);
		return;
	}

	cur_cpux = clk_get_rate(cpu_clk);
	before = clk_get_rate(axi_clk);
	axi_before_khz = before / 1000;

	if ((u64)before * V200AI_BSP_AXI_DIV >
	    (u64)cur_cpux + V200AI_BSP_AXI_DIV) {
		unsigned long target = cur_cpux / V200AI_BSP_AXI_DIV;

		ret = clk_set_rate(axi_clk, target);
		if (ret)
			pr_warn("v200ai-cpufreq: clk_set_rate(CLK_AXI, %lu Hz) failed: %d\n",
				target, ret);
	}

	cur_cpux_after = clk_get_rate(cpu_clk);
	after = clk_get_rate(axi_clk);
	axi_after_khz = after / 1000;

	axi_div3_ok = ret == 0 && after > 0 &&
		(u64)after * V200AI_BSP_AXI_DIV <=
			(u64)cur_cpux_after + V200AI_BSP_AXI_DIV;

	if (!axi_div3_ok)
		pr_warn("v200ai-cpufreq: CLK_AXI is not /%u (cpux_after=%lu kHz, axi_after=%lu kHz, set_ret=%d); clamping max to %u kHz\n",
			V200AI_BSP_AXI_DIV, cur_cpux_after / 1000, after / 1000,
			ret, V200AI_SAFE_AXI_DIV2_MAX_KHZ);

	clk_put(axi_clk);
}

static bool v200ai_needs_fallback_polling(void)
{
	struct device_node *zone;
	u32 polling_delay = 0;
	u32 polling_delay_passive = 0;

	zone = of_find_node_by_path("/thermal-zones/cpu-thermal");
	if (!zone)
		return true;

	of_property_read_u32(zone, "polling-delay", &polling_delay);
	of_property_read_u32(zone, "polling-delay-passive",
			     &polling_delay_passive);
	of_node_put(zone);

	return !polling_delay && !polling_delay_passive;
}

/* 旧 DTB 没有原生轮询时才使用；新 DTB（1000 ms）由温区自己驱动。 */
static void poll_temperature(struct work_struct *work);
static DECLARE_DELAYED_WORK(thermal_poll, poll_temperature);

static void poll_temperature(struct work_struct *work)
{
	struct thermal_zone_device *zone;

	zone = thermal_zone_get_zone_by_name("cpu-thermal");
	if (!IS_ERR(zone))
		thermal_zone_device_update(zone, THERMAL_EVENT_UNSPECIFIED);
	if (fallback_polling)
		schedule_delayed_work(&thermal_poll, msecs_to_jiffies(1000));
}

static int v200ai_set_rate(struct cpufreq_policy *policy, unsigned int index)
{
	unsigned long hz;

	if (index >= v200ai_nr)
		return -EINVAL;

	hz = (unsigned long)policy->freq_table[index].frequency * 1000UL;
	if (hz > ceiling_hz)
		return -EINVAL;

	return clk_set_rate(cpu_clk, hz);
}

static int v200ai_init_policy(struct cpufreq_policy *policy)
{
	/* 四个 A53 共用一个 pll-cpux 时钟和一条温控上限，只建一个 policy。 */
	cpumask_copy(policy->cpus, cpu_possible_mask);
	policy->clk = cpu_clk;
	cpufreq_generic_init(policy, v200ai_table, transition_latency_ns);
	policy->transition_delay_us = V200AI_TRANSITION_DELAY_US;
	/* clk_set_rate() 允许睡眠，不设置 fast_switch_possible。 */
	return 0;
}

static struct cpufreq_driver v200ai_driver = {
	.name = "v200ai-clock",
	.flags = CPUFREQ_CONST_LOOPS | CPUFREQ_IS_COOLING_DEV |
		 CPUFREQ_NEED_INITIAL_FREQ_CHECK,
	.init = v200ai_init_policy,
	.verify = cpufreq_generic_frequency_table_verify,
	.target_index = v200ai_set_rate,
	.get = cpufreq_generic_get,
	.attr = cpufreq_generic_attr,
};

static int __init v200ai_init(void)
{
	struct device *cpu;
	struct device_node *cpu_np;
	unsigned long boot_hz;
	int ret;

	if (!of_machine_is_compatible("custom,h6-v200ai") ||
	    !of_machine_is_compatible("allwinner,sun50i-h6"))
		return -ENODEV;

	cpu = get_cpu_device(0);
	if (!cpu || !cpu->of_node)
		return -ENODEV;
	cpu_np = cpu->of_node;

	cpu_clk = of_clk_get(cpu_np, 0);
	if (IS_ERR(cpu_clk))
		return PTR_ERR(cpu_clk);

	boot_hz = clk_get_rate(cpu_clk);
	transition_latency_ns = v200ai_get_transition_latency(cpu_np);

	v200ai_configure_axi(cpu_np);

	ret = v200ai_build_table(cpu_np);
	if (ret)
		goto put_clock;

	fallback_polling = v200ai_needs_fallback_polling();

	ret = cpufreq_register_driver(&v200ai_driver);
	if (ret)
		goto free_table;

	if (fallback_polling)
		schedule_delayed_work(&thermal_poll, 0);

	pr_info("v200ai-cpufreq: boot_khz=%lu axi_before_khz=%lu axi_after_khz=%lu min_khz=%u max_khz=%u entries=%u polling=%s\n",
		boot_hz / 1000, axi_before_khz, axi_after_khz,
		v200ai_table[0].frequency,
		v200ai_table[v200ai_nr - 1].frequency, v200ai_nr,
		fallback_polling ? "fallback" : "native");
	return 0;

free_table:
	kfree(v200ai_table);
	v200ai_table = NULL;
put_clock:
	clk_put(cpu_clk);
	return ret;
}

static void __exit v200ai_exit(void)
{
	fallback_polling = false;
	cancel_delayed_work_sync(&thermal_poll);
	cpufreq_unregister_driver(&v200ai_driver);
	kfree(v200ai_table);
	v200ai_table = NULL;
	clk_put(cpu_clk);
}

module_init(v200ai_init);
module_exit(v200ai_exit);
MODULE_LICENSE("GPL");
MODULE_DESCRIPTION("H6 V200-AI clock-only CPU cooling with BSP-aligned OPPs");
MODULE_SOFTDEP("pre: sun8i_thermal");

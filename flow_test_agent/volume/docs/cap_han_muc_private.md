# Cấp hạn mức không BPBĐ cho KH PRIVATE

## Business Objective

Kiểm tra điều kiện và tính hạn mức phê duyệt cho khách hàng định danh private.

## Calculation Flow

### Điều kiện vào luồng phê duyệt:

program = PAO
cc_program_code = NORMAL
priority_class = PRIVATE

### Tính thu nhập KH

#### Income 01 - Thu nhập từ nguồn lương tự động:

Rule:
Nếu is_payroll_customer = Y -> income_fr_payroll = avg_payroll_3m
Nếu is_payroll_customer khác Y -> income_fr_payroll = 0

Note: avg_payroll_3m = null -> income_fr_payroll = 0

#### Income 02 - Thu nhập từ tài sản ròng:

- Tính income từ casa:
    Nếu risk_segment_tcb = "ETB" AND transaction_status = "Active":
        income_fr_casa = avg_casa_6m * 0.0676 
    TH còn lại: income_fr_casa = 0

- Tính income từ td:
    Nếu (risk_segment_tcb = "ETB" AND transaction_status = "Active") OR td_maintenance_time >= 3
        income_fr_td = avg_td_6m * 0.0676
    TH còn lại: income_fr_td = 0

- Tính income từ bond:
    Nếu (risk_segment_tcb = "ETB" AND transaction_status = "Active") OR td_maintenance_time >= 3
        income_fr_bond = avg_bond_6m * 0.0676
    TH còn lại: income_fr_bond = 0

- Tính income từ fund:
    Nếu (risk_segment_tcb = "ETB" AND transaction_status = "Active") OR td_maintenance_time >= 3:
        income_fr_fund = avg_fund_6m * 0.0676
    TH còn lại: income_fr_fund = 0

- income_fr_cdbl = avg_td_cdbl_l6m * 0.0676

- income_fr_networth = income_fr_casa + income_fr_td + income_fr_bond + income_fr_fund + income_fr_down_payment + income_fr_cdbl

#### Income final (final_income) = MIN (declared_total_income, MAX(income_fr_networth, income_fr_payroll))

### Kiểm tra điều kiện filter khách hàng (Credit filter): 

Nếu KH Vi phạm 1 trong các điều kiện dưới trả cc_approval_result = REJECT; is_ko = Y và trả lý do reject theo aip_failure_reason
Nếu KH pass tất cả các điều kiện -> chuyển tính hạn mức phê duyệt

#### Tuổi KH: (age) từ 20 đến 68. Nếu vi phạm aip_failure_reason = RS_37

#### Thu nhập kê khai (declared_total_income) > 10 triệu. Nếu vi phạm trả 

#### Điều kiện về tác nghiệp thu hồi nợ:
Không chấp nhận đối với khách hàng: có Nợ quá hạn dưới 10 ngày trong 6 tháng gần nhất (max_dpd_l6m_tcb_of_customer > 0 và max_dpd_l6m_tcb_of_customer < 10) và đồng thời có kết quả tác nghiệp thu hồi nợ:
- Tác nghiệp thu hồi nợ trong 6 tháng gần đây cho thấy Khách hàng từ chối trả nợ từ 1 lần trở lên (xcc_num_rtp_cnt_l6m >=1)
- hoặc Khách hàng hứa trả nhưng không giữ lời hứa từ 2 lần trở lên (xcc_num_bptp_cnt_l6m > 2)
Nếu vi phạm trả aip_failure_reason = RS_375

### Tính hạn mức phê duyệt (Calculate USC Limit)

#### Calculate 01 - Calculate USC Limit By AUM 6M

Output:
Hạn mức theo AUM 6M (usc_limit_by_aum_l6m)

Description:
Tính hạn mức dựa trên AUM bình quân 6 tháng gần nhất.

Formula:
(td_avg_l180d_t1 + bond_avg_l180d_t1 + fund_avg_l180d_t1 + cdbl_avg_l180d_t1) * 0.1

---

#### Calculate 02 - Calculate USC Limit By AUM 3M

Output:
Hạn mức theo AUM 3M.

Description:
Tính hạn mức dựa trên AUM bình quân 3 tháng gần nhất.

Formula:
(td_avg_l90d_t1 + bond_avg_l90d_t1 + fund_avg_l90d_t1 + cdbl_avg_l90d_t1) * 0.05

---

#### Calculate 03 - Determine Benchmark Multiplier

Output:
Hệ số Benchmark

Description:
Xác định hệ số theo Benchmark

Decision Table:

| Condition | benchmark_multiplier|
|------------|------------|
| AUM 6M > 50 tỷ | 1.2 |
| 10 tỷ <= AUM 6M <= 50 tỷ | 1.1 |
| 0 < AUM 6M < 10 tỷ | 1 |
| AUM 6M = 0 hoặc không có giá trị | 0 |
| AUM 6M < 0 | 0 |

AUM 6M = (td_avg_l180d_t1 + bond_avg_l180d_t1 + fund_avg_l180d_t1 + cdbl_avg_l180d_t1)
Điều kiện bổ sung:  điều kiện Hạn mức thẻ tín dụng cao nhất tại các TCTD Khác (max_cc_limit_other_fis_cic_s11t) >= 2 tỷ; Nếu Hạn mức thẻ tín dụng cao nhất tại các TCTD Khác < 2 tỷ thì Hệ số Benchmark = 0

---

#### Calculate 04 - Calculate USC Limit By Benchmark

Output:
Hạn mức theo Benchmark (usc_limit_by_benchmarking)

Description:
Tính hạn mức Bench marking dựa trên hạn mức thẻ tín dụng tại các TCTD khác

Formula:
max_cc_limit_other_fis_cic_s11t * benchmark_multiplier

---

#### Calculate 05 - Calculate Maximum Limit By DSC

Output:
Hạn mức theo DSC (max_usc_limit_by_remaining_repayment)

Description:
Tính hạn mức dựa trên khả năng trả nợ còn lại của KH

Formula:
(final_income * 0.95 - total_monthly_payment) / 0.05

Special Rule:
Nếu kết quả < 0 trả output = 0

---

#### Calculate 06 - Determine Minimum Limit

Output:
min_usc_limit_by_rating

Description:
Tính hạn mức tối thiểu đối với khách hàng dựa theo rating

Decision Table:

| priority_program | pd | min_usc_limit_by_rating (đơn vị Triệu đồng) |
|------------|------------|------------|
| AUM | 0 < pd <= 0.0028 | 500 |
| AUM | 0.0028 < pd <= 0.0135 | 500 |
| AUM | 0.0135 < pd <= 0.0427 | 400 |
| AUM | pd = Null | 400 |
| AUM | pd > 0.0427 | 0 |
| FAMILY | 0 < pd <= 0.0028 | 100 |
| FAMILY | 0.0028 < pd <= 0.0135 | 100 |
| FAMILY | 0.0135 < pd <= 0.0427 | 100 |
| FAMILY | pd = Null | 100 |
| FAMILY | pd > 0.0427 | 0 |
| CORPORATE.X.PLUS | 0 < pd <= 0.0427 | 500 |
| CORPORATE.X.PLUS | pd = Null | 500 |
| CORPORATE.X.PLUS | pd > 0.0427 | 0 |
| CORPORATE.PLUS | 0 < pd <= 0.0427 | 500 |
| CORPORATE.PLUS | pd = Null | 500 |
| CORPORATE.PLUS | pd > 0.0427 | 0 |
| Các chương trình còn lại | 0 < pd <= 0.0427 | 300 |
| Các chương trình còn lại | pd = Null  | 300 |
| Các chương trình còn lại | pd > 0.0427 | 0 |

Special Rule:
pd = 0 được coi là pd = Null.

---

#### Calculate 07 - Calculate Capacity Based Limit

Output:
Hạn mức theo năng lực (available_usc_limit)

Description:
Tính hạn theo năng lực khách hàng, combine hạn mức thành phần

Formula: MIN(max_usc_limit_by_remaining_repayment, MAX(usc_limit_by_benchmarking, usc_limit_by_aum_l6m, usc_limit_by_aum_l3m))

---

#### Calculate 08 - Determine Maximum Policy Limit

Output:
Hạn mức tối đa theo khách hàng (max_usc_limit_by_private_customer)

Description:
Tính hạn tối đa được cấp theo quy định chính sách

Decision Table:

| Condition | max_usc_limit_by_private_customer |
|------------|------------|
| AUM 3M WITH CASA >= 100 tỷ | 20 tỷ |
| AUM 3M WITH CASA < 100 tỷ | 10 tỷ |

AUM 3M WITH CASA = (aum_3m_with_casa = td_avg_l90d_t1 + bond_avg_l90d_t1 + fund_avg_l90d_t1 + casa_avg_l90d_t1 + cdbl_avg_l90d_t1)

---

#### Calculate 09 - Calculate Final USC Limit

Output:
Hạn mức không BPBĐ normal (max_usc_limit_fn_normal)
Hạn mức không BPBĐ (max_usc_limit)

Description:
Tính hạn cuối cùng KH được cấp

Formula: 
max_usc_limit_fn_normal = max_usc_limit = MIN(max_usc_limit_by_private_customer, MAX(available_usc_limit, min_usc_limit_by_rating))

Note: 
Làm tròn xuống đến hàng triệu; VD kết quả 30999999 -> trả 30000000


### Phân bổ hạn mức theo sản phẩm:

#### hạn mức phân bổ CC:
- cc_allocation_rate = 1
- max_cc_limit_allocated = cc_allocation_rate * max_usc_limit

Note: đối với khách hàng có khoản vay tại công ty tài chính (having_facilities_nonbankfi = Y) khoặc không vẫn áp dụng hệ số phân bổ cc_allocation_rate = 1

#### hạn mức phân bổ CC:
- mc_allocation_rate = 1
- max_mc_limit_allocated = MIN (mc_allocation_rate * max_usc_limit, 3 tỷ)

Note: đối với khách hàng có khoản vay tại công ty tài chính (having_facilities_nonbankfi = Y) khoặc không vẫn áp dụng hệ số phân bổ mc_allocation_rate = 1

#### hạn mức phân bổ PIL:
Nếu hạn mức > 20 triệu và tuổi khách hàng > 67
    max_pil_limit_allocated = 0
TH còn lại:
    - pil_allocation_rate = 1
    - max_pil_limit_allocated = pil_allocation_rate * max_usc_limit

#### hạn mức phân bổ RCL:
Nếu hạn mức > 20 triệu và tuổi khách hàng > 67
    max_rcl_limit_allocated = 0
TH còn lại:
    - rcl_allocation_rate = 1
    - max_rcl_limit_allocated = rcl_allocation_rate * max_usc_limit
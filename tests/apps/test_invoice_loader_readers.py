"""
Invoice Loader's vendor readers, on layout text as pdfplumber gives it for each
vendor's PDF invoices (lines shortened from FY2026 invoices).
"""

from libsys_airflow.plugins.invoice_loader import readers


def _refs(invoice):
    return [(x["orderRef"], x["quantity"], x["price"]) for x in invoice["lines"]]


def test_amazon():
    invoice = readers.amazon(
        [
            "            Invoice # 13R1-F7J9-RGDY | June 01, 2026",
            "    Shipping & handling                   $ 59.41",
            "     1 5/20/26 254677-1 Carmelina                         1 $16.95  $16.95  9.750%",
            "                    ASIN: B00000DUHK Order # 113-7866332-5421006",
            "     2 5/22/26 254277 The Education Myth: How Human Capital 2 $61.12 $122.24 9.750%",
        ]
    )
    assert invoice["header"]["invoiceNumber"] == "13R1-F7J9-RGDY"
    assert invoice["header"]["invoiceDate"] == "2026-06-01"
    assert _refs(invoice) == [("254677-1", 1, 16.95), ("254277", 2, 61.12)]


def test_cnpiec_uses_the_net_dollar_amount():
    invoice = readers.cnpiec(
        [
            "   CASE NO. REF.(Order TITLE NO./ISBN QTY  TITLE   PRICE(RMB) PRICE(USD) DISC.%",
            "    8     133451 9787573211675 1 汉月法藏禅师   158.00  22.57 10%off 142.20  20.31",
            "    8",
            "           83848 9787108059345 1 迅三部曲：第一卷)   168.00  24.00 10%off 151.20  21.60",
            "    4-5   255025  9787559833709 1 徽州文书 16800.00 2434.78 36%off 10752.00 1558.26",
            "            261323                                                     4091.62",
            "                                                     Shipping(USD):109.00",
        ]
    )
    assert _refs(invoice) == [
        ("133451", 1, 20.31),
        ("83848", 1, 21.6),
        ("255025", 1, 1558.26),
        ("261323", 1, 4091.62),
    ]


def test_cibtc_keeps_old_standing_order_references_for_staff():
    invoice = readers.cibtc(
        [
            " INVOICE NO.",
            " Stanford University    JGE2026CB00472FG",
            " USA        qx 7/1/2026      DATE: 2026-03-23 PAGE:    1",
            " 0005  149631     9787101160147 1  《大正藏》疑难字考释      66.91 0.00  66.91      0.00",
            " 0002  270485F08 S/O XCB5820542 1  中国科学院统计年鉴．2025  55.14 10.00 49.63  0.00",
            "               221824F17                1 Literature 2026.11-2027.11  320.00   320.00",
        ]
    )
    assert invoice["header"]["invoiceNumber"] == "JGE2026CB00472FG"
    assert invoice["header"]["invoiceDate"] == "2026-03-23"
    assert _refs(invoice) == [
        ("149631", 1, 66.91),
        ("270485F08", 1, 49.63),
        ("221824F17", 1, 320.0),
    ]


def test_japan_reads_dollars_and_skips_charges():
    invoice = readers.japan(
        [
            "  STANFORD UNIVERSITY T O K Y O Apr. 24 2026",
            "  STANFORD, CA 94305-3106       I N V O IC E N O . 179-32125379",
            "  ST38  244108           1   2 図書館学関係文献目録集成    SET   35,200    227.09  [dis]",
            "        244111               1 アフガニスタン書誌              20,000    129.03",
            "  7-9   250069           1  150 染織α〔古書〕         SET  150,000    967.74  NET",
            "                                                 *HC  22,500    145.16",
            "        SO/372099F09/2009      1 エネルギー白書      2024 年版     3,800     27.14",
            "                         1  150                     ¥ ***150,000 $ ****967.74",
        ]
    )
    assert invoice["header"]["invoiceNumber"] == "179-32125379"
    assert invoice["header"]["invoiceDate"] == "2026-04-24"
    assert _refs(invoice) == [
        ("244108", 1, 227.09),
        ("244111", 1, 129.03),
        ("250069", 1, 967.74),
        ("372099F09", 1, 27.14),
    ]


def test_panmun():
    invoice = readers.panmun(
        [
            "    (Date Shipped Via: 2026/04/23 Sea ) ( I nvoice Date: 2026/04/20 ) "
            "( I nvoice No: PK260074 ) ( KFKOREA ) P A G E : 1 / 2",
            "    247042         1 Nam-Pukhan sahoe pojang Choŭn Ttang 2025 9791138847865 19.36",
            "    247057     Set 1 Marŭn kaji e param Yongk'om  2021   9791190153676   161.83",
            "               ( * Postage Charge US $ 103.64 )",
        ]
    )
    assert invoice["header"]["invoiceNumber"] == "PK260074"
    assert invoice["header"]["invoiceDate"] == "2026-04-20"
    assert _refs(invoice) == [("247042", 1, 19.36), ("247057", 1, 161.83)]
    assert invoice["lines"][0]["title"] == "Nam-Pukhan sahoe pojang Choŭn Ttang"


def test_jifeng_price_is_per_copy():
    invoice = readers.jifeng(
        [
            "                    Invoice No. JF-Stanford-0611(2)",
            "                  Invoice Date: September 25, 2025",
            "     198928      学习《中国共产党党员教育管理⼯作条例》      2    9787509912164    $3.00",
            "     198929      Another title                          1    $4.50",
            "                                       Shipping Fee: $0.75",
        ]
    )
    assert invoice["header"]["invoiceDate"] == "2025-09-25"
    assert _refs(invoice) == [("198928", 2, 3.0), ("198929", 1, 4.5)]


def test_ferdosi_order_numbers_end_the_designation():
    invoice = readers.ferdosi(
        [
            "                                   Invoice No. 125229",
            "                                   Invoice date 2026-05-18",
            "  9786002291844 Tihran khiyaban Ashaykh Hadi 188750 1  st    17,65 17,65",
            "  9781916635326 Safarnamah i Sang Khara188735      1  st    14,41 14,41",
            "  9789199068985 Majami#i #umumi vasakhtharhayi 1 St 22,85 22,85",
            "            Faransah 253491",
            "  9781326570415 Igzistansiyalism va isalat i guh 253556      16,56 16,56",
            "  Excl. VAT                   Total                         DUE PAYMENT",
            "  84,40                    84,40                    USD 84,40",
        ]
    )
    assert invoice["header"]["invoiceNumber"] == "125229"
    assert invoice["header"]["currency"] == "USD"
    assert _refs(invoice) == [
        ("188750", 1, 17.65),
        ("188735", 1, 14.41),
        ("253491", 1, 22.85),
        ("253556", 1, 16.56),
    ]


def test_asian_culture_skips_boxes_donations_and_postage():
    invoice = readers.asian_culture(
        [
            "          DATE  October 16 2025    INVOICE NO 25209",
            "           BOX #1                                                 $    .00",
            "           166501  In'gong chinung ch'ongso (98 vols)        98   $  884.00",
            "          627638F21 Yosong, yoksa sok ui chuch'ejogin sam    1    $  30.00",
            "          ASEA-529 Seoul, Modern times (donation)            1    $    .00",
            "          POSTAGE1 SURFACE MAIL ( 3 BOXES )                       $  191.00",
        ]
    )
    assert invoice["header"]["invoiceDate"] == "2025-10-16"
    assert _refs(invoice) == [("166501", 1, 884.0), ("627638F21", 1, 30.0)]


def test_beijing():
    invoice = readers.beijing(
        [
            "                                     INVOICE NO:STF2610",
            "                                     DATE:12TH.Mar.2026",
            "      04#  172128/standing ord东亚评论第42辑           1本  11.62        11.62",
            "      04#  235615F08/2008 岳阳统计数据集2024-2025       1本  55.88   10%off50.29",
            "     01#-04# 197690/rush 伪满时期史料类编(全34册)    3830.99 50%off 1915.49",
            "     08#   197695/rush 雍正开化鱼鳞图册（全8册）             2套  2112.68 45%off 1161.97",
        ]
    )
    assert invoice["header"]["invoiceDate"] == "2026-03-12"
    assert _refs(invoice) == [
        ("172128", 1, 11.62),
        ("235615F08", 1, 50.29),
        ("197690", 1, 1915.49),
        ("197695", 2, 1161.97),
    ]


def test_an_unreadable_date_is_left_for_staff():
    assert readers.iso_date("31/31/2026") == ""
    assert readers.money("3 660,80") == 3660.8
    assert readers.money("1,234.56") == 1234.56

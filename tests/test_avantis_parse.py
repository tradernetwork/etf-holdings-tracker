"""A cash row on an Avantis page must not swallow the stock listed after it."""
from scrape_avantis import parse_avantis_holdings

STOCK = ('{name:"%s",ticker:"%s",securityType:"COMMON STOCK",cusip:"1",isin:"US1",sedol:"2",shareQuantity:"409538",'
         'contractCount:"0",baseMarketValue:"13285412.72",weight:"0.04%%",coupon:"0",maturityDate:"",sector:"FINANCIALS",'
         'country:"UNITED STATES"}')
CASH = ('{name:"US DOLLAR",ticker:"",securityType:null,cusip:"999USDZ92",isin:"",sedol:"",shareQuantity:"-11156730",'
        'contractCount:"0",baseMarketValue:"-11156730.00",weight:"-0.04%",coupon:"0",maturityDate:"",sector:null,country:null}')


def test_the_stock_after_a_cash_row_is_kept():
    script = 'x=[' + ','.join([STOCK % ('WORTHINGTON', 'WS'), CASH, STOCK % ('WASHINGTON TRUST', 'WASH'), STOCK % ('VIRTUS', 'VRTS')]) + ']'
    rows = parse_avantis_holdings(script)
    assert [r['ticker'] for r in rows] == ['WS', 'WASH', 'VRTS']
    assert rows[1] == {
        'name': 'WASHINGTON TRUST', 'ticker': 'WASH', 'securityType': 'COMMON STOCK', 'cusip': '1', 'isin': 'US1', 'sedol': '2',
        'shareQuantity': '409538', 'baseMarketValue': '13285412.72', 'weight': '0.04%', 'coupon': '0', 'maturityDate': '',
        'sector': 'FINANCIALS', 'country': 'UNITED STATES',
    }


def test_a_stock_with_an_empty_field_and_an_odd_name_is_kept():
    odd = (STOCK % ('A {B} \\"C\\" CO', 'ODD')).replace('sector:"FINANCIALS"', 'sector:null')
    rows = parse_avantis_holdings(odd + ',' + STOCK % ('NEXT', 'NXT'))
    assert [r['ticker'] for r in rows] == ['ODD', 'NXT']
    assert rows[0]['sector'] == ''

"""Render the scoped teardown permissions as separate bounded IAM managed policies."""
import json
from pathlib import Path
import yaml


class Loader(yaml.SafeLoader):
    pass


def intrinsic(loader, tag, node):
    if tag not in ('Ref','Sub','GetAtt','Join','Split','Equals'):
        raise ValueError('unexpected CloudFormation intrinsic '+tag)
    value=(loader.construct_sequence(node,deep=True) if isinstance(node,yaml.SequenceNode)
           else loader.construct_scalar(node))
    if tag=='GetAtt' and isinstance(value,str):
        value=value.split('.',1)
    return {(tag if tag=='Ref' else 'Fn::'+tag):value}


Loader.add_multi_constructor('!',intrinsic)


def render(directory):
    tpl=yaml.load((directory/'timer.yaml').read_text(),Loader=Loader)
    extra=yaml.load((directory/'cleanup-access.yaml').read_text(),Loader=Loader)
    if not extra or not isinstance(extra,list):
        raise ValueError('missing workload cleanup permissions')
    groups=[[]]
    for stmt in extra:
        if stmt.get('Effect')!='Allow' or not stmt.get('Resource') or not stmt.get('Action'):
            raise ValueError('invalid cleanup statement')
        if groups[-1] and len(json.dumps(groups[-1]+[stmt]))>2750:
            groups.append([])
        groups[-1].append(stmt)
    if len(groups)>9:
        raise ValueError('too many cleanup policies')
    names=[]
    for idx,group in enumerate(groups):
        name='ScopedCleanup'+str(idx+1)
        tpl['Resources'][name]={'Type':'AWS::IAM::ManagedPolicy','Properties':{
            'Roles':[{'Ref':'CleanupRole'}],'PolicyDocument':{'Version':'2012-10-17','Statement':group}}}
        names.append(name)
    tpl['Resources']['CleanupProject']['DependsOn']=names
    return json.dumps(tpl,separators=(',',':'))


if __name__=='__main__':
    print(render(Path(__file__).resolve().parent))

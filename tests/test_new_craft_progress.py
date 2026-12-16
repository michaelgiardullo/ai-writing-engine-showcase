from unittest.mock import Mock
from src.classification.classifier import Classifier
from src.classification.document import classify_document

def test_progress_and_resume(tmp_path):
    answer={"units":[{"start":1,"end_exclusive":3,"kind":"passage","labels":[{"id":"scene.01","reason":"Relevant"}],"reason":"Complete"}],"review_notes":""}
    model=Mock(return_value=answer)
    progress=Mock()
    classifier=Classifier({"scene.01":"Purpose"},model)
    rows=[(1,1,"First."),(1,2,"Second.")]
    a=classify_document(classifier,"craft","book.pdf","a"*64,rows,tmp_path,progress_callback=progress)
    progress.assert_called_once_with("book.pdf",2,2,1)
    assert model.call_count==2
    b=classify_document(classifier,"craft","book.pdf","a"*64,rows,tmp_path,progress_callback=progress)
    assert a==b
    assert model.call_count==2
